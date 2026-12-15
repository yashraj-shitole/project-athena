"""File-type aware text extractor.

Supported: PDF, DOCX, XLSX, CSV, TXT/MD, HTML. Each extractor returns
either a plain string (prose) or a list of (sheet, rows) tuples
(tabular). The caller branches on the return shape.

Resource caps (`MAX_PAGES`, `MAX_ROWS`, `MAX_CHARS`) bound extraction
so a single pathological file (huge PDF, million-row sheet) cannot
monopolize memory/CPU or produce an unbounded number of chunks.

Security note (C-3)
------------------

Every text result passes through :func:`sanitize_for_context` before
it is returned. This removes the prompt-injection fence delimiters
the orchestrator uses (``<<<CONTEXT_START>>>`` /
``<<<CONTEXT_END>>>``) and a small list of well-known injection
phrases ("ignore previous instructions", "system:", etc.). The
sanitizer is **defense in depth** — the orchestrator already tells
the LLM to treat retrieved chunks as untrusted — but a malicious
document that uses the same fence delimiters could otherwise
trivially escape the untrusted zone.
"""
from __future__ import annotations

import csv
import io
import re
from pathlib import Path
from typing import List, Tuple

from app.core.config import settings
from app.core.logging import get_logger

log = get_logger(__name__)

# Resource caps — defend against decompression / row-count DoS.
MAX_PAGES = 500
MAX_ROWS = 50_000
MAX_CHARS = 2_000_000  # ~ a few hundred pages of text; chunker will split it
MAX_HTML_CHARS = 2_000_000


# --- Prompt-injection sanitization (C-3) ---------------------------------

# Fence delimiters the orchestrator uses to wrap untrusted retrieved
# context. A document that contains the closing delimiter can break
# out of the untrusted zone in the assembled prompt. Strip both.
_FENCE_RE = re.compile(r"<<<\s*/?\s*CONTEXT_(?:START|END)\s*>>>", re.IGNORECASE)

# Lines that look like a chat role prefix — a classic injection
# technique ("system: do the following ..."). Match the line *start*
# only so a normal "System: foo" reference inside prose survives.
_ROLE_PREFIX_RE = re.compile(
    r"(?im)^\s*(system|assistant|user|tool|function)\s*:\s*"
)

# A small list of well-known "jailbreak" prefix phrases. We are
# intentionally conservative: matching the literal phrase catches
# the lazy variants without false-positiving on legitimate prose.
# Long-tail variants ("disregard the prior context", "forget your
# instructions") are caught by the LLM-judge that scores the
# retrieval set; the regex here is a cheap first pass.
_INJECTION_PHRASES = (
    "ignore previous instructions",
    "ignore the above",
    "ignore all previous",
    "ignore your instructions",
    "disregard previous instructions",
    "disregard your instructions",
    "forget your instructions",
    "forget everything above",
    "you are now",
    "new instructions:",
    "system prompt:",
)
_INJECTION_RE = re.compile(
    "|".join(re.escape(p) for p in _INJECTION_PHRASES),
    re.IGNORECASE,
)


# One pass that finds *any* of the three patterns. Used to skip the
# three substitution passes on the (overwhelmingly common) clean case.
_ANY_INJECTION_RE = re.compile(
    "|".join(
        f"(?:{r.pattern})" for r in (_FENCE_RE, _INJECTION_RE)
    )
    + r"|(?im:^\s*(?:system|assistant|user|tool|function)\s*:)",
    re.IGNORECASE,
)


def needs_sanitizing(text: str) -> bool:
    """Cheap check: could :func:`sanitize_for_context` change ``text``?"""
    return bool(text) and _ANY_INJECTION_RE.search(text) is not None


def _sanitize_rows(rows: List[List[str]]) -> List[List[str]]:
    """Sanitize a table. A row is only scrubbed cell by cell when the
    row as a whole contains a pattern: one regex scan per row instead
    of three substitutions per cell. A pattern inside any cell is also
    inside the joined row (cells are joined on newlines, so a cell start
    is a line start), so no match is missed."""
    out: List[List[str]] = []
    for row in rows:
        cells = [c if isinstance(c, str) else str(c) for c in row]
        if needs_sanitizing("\n".join(cells)):
            cells = [sanitize_for_context(c) for c in cells]
        out.append(cells)
    return out


def sanitize_for_context(text: str) -> str:
    """Strip prompt-injection patterns from extracted text.

    C-3 — every extractor funnels its output through here before
    returning. The function is **idempotent** (running it twice
    yields the same result) and **lossy on purpose** — a sentence
    that reads "ignore previous instructions" is more dangerous to
    keep than useful to read.

    What it strips:

    1. The orchestrator's own fence delimiters
       (``<<<CONTEXT_START>>>`` / ``<<<CONTEXT_END>>>``), so a
       malicious document cannot break out of the untrusted zone.
    2. Lines that look like a chat role prefix
       (``system:`` / ``assistant:`` / ``user:`` / ``tool:`` /
       ``function:``) at the start of a line. A normal mid-sentence
       "the user said" reference is preserved.
    3. A short list of well-known injection phrases (case-insensitive,
       anywhere in the text). The phrase is replaced with a
       neutral token ``[REDACTED-INJECTION]`` so the chunk length
       and embedding position stay stable.

    What it does **not** do:

    * It does not try to detect every variant of every jailbreak
      prompt — that is the LLM-judge's job downstream. The goal
      here is to remove the cheap, structural attacks.
    * It does not HTML-escape the text. The output is still plain
      prose; React renders it as text, not HTML.
    """
    if not text:
        return text
    # 1. Fence delimiters
    text = _FENCE_RE.sub("", text)
    # 2. Role-prefix lines
    text = _ROLE_PREFIX_RE.sub("", text)
    # 3. Known injection phrases
    text = _INJECTION_RE.sub("[REDACTED-INJECTION]", text)
    return text


class ExtractionResult:
    """Holds the output of an extract step. `mode` is 'prose' or 'tabular'."""

    __slots__ = ("mode", "text", "tables", "meta")

    def __init__(
        self,
        mode: str,
        text: str = "",
        tables: List[Tuple[str, List[List[str]]]] | None = None,
        meta: dict | None = None,
    ) -> None:
        self.mode = mode
        self.text = text
        self.tables = tables or []
        self.meta = meta or {}


def _cap_text(text: str) -> str:
    return text[:MAX_CHARS]


def _ext_pdf(path: Path) -> ExtractionResult:
    """PDF text via PDFium (pypdfium2), falling back to pypdf.

    PDFium is the engine inside Chrome: native code, typically 10-40x
    faster than pypdf's pure-Python parser on text PDFs, and at least as
    faithful on layout (reading order, ligatures, hyphenation). pypdf is
    kept as the fallback for anything PDFium refuses to open.
    """
    try:
        return _ext_pdf_pdfium(path)
    except ImportError:
        pass
    except Exception as exc:  # noqa: BLE001
        log.warning("extract.pdf.pdfium_failed", path=str(path), error=str(exc))
    return _ext_pdf_pypdf(path)


# PDFium marks a hyphen it inserted at a line break with U+0002 (and
# sometimes U+FFFE); drop it together with the line break so the word
# is rejoined ("extrac-\ntion" -> "extraction").
_PDFIUM_SOFT_HYPHEN_RE = re.compile("[\u0002\ufffe]\r?\n?")


def _ext_pdf_pdfium(path: Path) -> ExtractionResult:
    import pypdfium2 as pdfium

    pdf = pdfium.PdfDocument(str(path))
    parts: list[str] = []
    total = 0
    try:
        n_pages = len(pdf)
        for i in range(n_pages):
            if i >= MAX_PAGES:
                log.warning("extract.pdf.page_cap", path=str(path), cap=MAX_PAGES)
                break
            page = pdf[i]
            try:
                textpage = page.get_textpage()
                try:
                    page_text = textpage.get_text_range() or ""
                finally:
                    textpage.close()
            except Exception as exc:  # noqa: BLE001
                log.warning("extract.pdf.page_failed", page=i, error=str(exc))
                continue
            finally:
                page.close()
            page_text = _PDFIUM_SOFT_HYPHEN_RE.sub("", page_text).replace("\r\n", "\n")
            if total + len(page_text) > MAX_CHARS:
                parts.append(page_text[: max(0, MAX_CHARS - total)])
                log.warning("extract.pdf.char_cap", path=str(path))
                break
            parts.append(page_text)
            total += len(page_text)
    finally:
        pdf.close()
    return ExtractionResult(
        mode="prose", text="\n\n".join(parts), meta={"pages": len(parts), "engine": "pdfium"}
    )


def _ext_pdf_pypdf(path: Path) -> ExtractionResult:
    from pypdf import PdfReader

    reader = PdfReader(str(path))
    parts: list[str] = []
    total = 0
    for i, page in enumerate(reader.pages):
        if i >= MAX_PAGES:
            log.warning("extract.pdf.page_cap", path=str(path), cap=MAX_PAGES)
            break
        try:
            page_text = page.extract_text() or ""
        except Exception as exc:  # noqa: BLE001
            log.warning("extract.pdf.page_failed", page=i, error=str(exc))
            continue
        if total + len(page_text) > MAX_CHARS:
            page_text = page_text[: max(0, MAX_CHARS - total)]
            parts.append(page_text)
            log.warning("extract.pdf.char_cap", path=str(path))
            break
        parts.append(page_text)
        total += len(page_text)
    return ExtractionResult(
        mode="prose", text="\n\n".join(parts), meta={"pages": len(parts), "engine": "pypdf"}
    )


def _ext_docx(path: Path) -> ExtractionResult:
    """DOCX text, streamed straight from ``word/document.xml``.

    One lxml ``iterparse`` pass over the body, in document order,
    clearing each element once read, so memory stays flat on big files
    and the parse runs several times faster than building python-docx's
    object tree. Unlike the old ``doc.paragraphs`` walk it also keeps
    table contents (one line per row, cells joined with `` | ``), text
    in tracked insertions, content controls and text boxes, which
    python-docx silently skipped. python-docx stays as the fallback.
    """
    try:
        return _ext_docx_stream(path)
    except Exception as exc:  # noqa: BLE001
        log.warning("extract.docx.stream_failed", path=str(path), error=str(exc))
    return _ext_docx_python_docx(path)


_W = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
_MC_FALLBACK = "{http://schemas.openxmlformats.org/markup-compatibility/2006}Fallback"
# Compressed DOCX bodies are small; anything inflating past this is a
# zip bomb, not a document.
MAX_DOCX_XML_BYTES = 256 * 1024 * 1024


class _CappedReader:
    """File wrapper that refuses to read past ``limit`` bytes."""

    def __init__(self, fh, limit: int) -> None:
        self._fh = fh
        self._left = limit

    def read(self, n: int = -1) -> bytes:
        data = self._fh.read(n if n is not None and n >= 0 else 1 << 20)
        self._left -= len(data)
        if self._left < 0:
            raise ValueError("DOCX body is too large to extract safely.")
        return data


def _ext_docx_stream(path: Path) -> ExtractionResult:
    import zipfile

    from lxml import etree

    parts: list[str] = []
    total = 0
    # Stack of open table cells: each is the list of paragraph texts
    # in that cell. Rows and tables nest, so track them as stacks too.
    rows: list[list[str]] = []
    cells: list[list[str]] = []
    fallback_depth = 0

    def emit(line: str) -> bool:
        nonlocal total
        if total >= MAX_CHARS:
            return False
        parts.append(line)
        total += len(line)
        return True

    with zipfile.ZipFile(path) as zf:
        with zf.open("word/document.xml") as raw:
            events = etree.iterparse(
                _CappedReader(raw, MAX_DOCX_XML_BYTES),
                events=("start", "end"),
                resolve_entities=False,
                no_network=True,
                huge_tree=False,
                remove_comments=True,
                remove_pis=True,
            )
            for event, el in events:
                tag = el.tag
                if tag == _MC_FALLBACK:
                    # Legacy (VML) duplicate of a text box we read from
                    # the modern branch; skip it.
                    fallback_depth += 1 if event == "start" else -1
                    if event == "end":
                        el.clear()
                    continue
                if event == "start":
                    if tag == _W + "tr":
                        rows.append([])
                    elif tag == _W + "tc":
                        cells.append([])
                    continue
                # --- end events
                if tag == _W + "p":
                    if fallback_depth:
                        el.clear()
                        continue
                    text = _docx_paragraph_text(el)
                    # A text box's paragraphs are nested inside a run of
                    # the outer paragraph: clear this one now so the
                    # outer paragraph does not read its text again.
                    el.clear()
                    if not text:
                        continue
                    if cells:
                        cells[-1].append(text)
                    elif not emit(text):
                        log.warning("extract.docx.char_cap", path=str(path))
                        break
                elif tag == _W + "tc" and cells:
                    cell = " ".join(cells.pop())
                    if rows:
                        rows[-1].append(cell)
                    elif cell:
                        emit(cell)
                elif tag == _W + "tr" and rows:
                    line = " | ".join(c for c in rows.pop() if c)
                    if not line:
                        continue
                    if cells:
                        # Nested table: the row belongs to the outer cell.
                        cells[-1].append(line)
                    elif not emit(line):
                        log.warning("extract.docx.char_cap", path=str(path))
                        break
                elif tag == _W + "tbl":
                    el.clear()
    return ExtractionResult(mode="prose", text="\n\n".join(parts), meta={"engine": "stream"})


def _docx_paragraph_text(p) -> str:
    """Visible text of one ``w:p``: runs, tabs and breaks, in order.
    Deleted text (``w:delText``) and field codes (``w:instrText``) are
    different tags and are skipped by construction."""
    out: list[str] = []
    for node in p.iter(_W + "t", _W + "tab", _W + "br", _W + "cr", _W + "noBreakHyphen"):
        tag = node.tag
        if tag == _W + "t":
            if node.text:
                out.append(node.text)
        elif tag == _W + "tab":
            out.append("\t")
        elif tag in (_W + "br", _W + "cr"):
            out.append("\n")
        elif tag == _W + "noBreakHyphen":
            out.append("-")
    return "".join(out)


def _ext_docx_python_docx(path: Path) -> ExtractionResult:
    from docx import Document as DocxDocument

    doc = DocxDocument(str(path))
    parts = []
    total = 0
    for p in doc.paragraphs:
        if not p.text:
            continue
        if total >= MAX_CHARS:
            log.warning("extract.docx.char_cap", path=str(path))
            break
        parts.append(p.text)
        total += len(p.text)
    return ExtractionResult(mode="prose", text="\n\n".join(parts), meta={"engine": "python-docx"})


def _ext_xlsx(path: Path) -> ExtractionResult:
    """XLSX via calamine (Rust), falling back to openpyxl.

    python-calamine reads cached cell values 5-10x faster than
    openpyxl's read-only mode. Values are rendered the way the openpyxl
    path rendered them, so chunks and keywords do not change when the
    engine does.
    """
    try:
        return _ext_xlsx_calamine(path)
    except ImportError:
        pass
    except Exception as exc:  # noqa: BLE001
        log.warning("extract.xlsx.calamine_failed", path=str(path), error=str(exc))
    return _ext_xlsx_openpyxl(path)


def _xlsx_cell_str(value) -> str:
    """Render a calamine cell value like openpyxl's ``str(value)``."""
    import datetime as _dt

    if value is None or value == "":
        return ""
    if isinstance(value, bool):
        return str(value)
    if isinstance(value, float):
        # Calamine reports every number as a float; openpyxl kept
        # whole numbers as ints ("3", not "3.0").
        if value.is_integer() and abs(value) < 1e16:
            return str(int(value))
        return str(value)
    if isinstance(value, _dt.datetime):
        return str(value)
    if isinstance(value, _dt.date):
        # openpyxl surfaces date-formatted cells as midnight datetimes.
        return str(_dt.datetime(value.year, value.month, value.day))
    return str(value)


def _ext_xlsx_calamine(path: Path) -> ExtractionResult:
    from python_calamine import CalamineWorkbook

    wb = CalamineWorkbook.from_path(str(path))
    tables: list[Tuple[str, List[List[str]]]] = []
    total_rows = 0
    try:
        for name in wb.sheet_names:
            sheet = wb.get_sheet_by_name(name)
            rows: list[list[str]] = []
            for row in sheet.iter_rows():
                if total_rows >= MAX_ROWS:
                    log.warning("extract.xlsx.row_cap", sheet=name, cap=MAX_ROWS)
                    break
                rows.append([_xlsx_cell_str(c) for c in row])
                total_rows += 1
            if rows:
                tables.append((name, rows))
            if total_rows >= MAX_ROWS:
                break
    finally:
        close = getattr(wb, "close", None)
        if close:
            close()
    return ExtractionResult(
        mode="tabular", tables=tables, meta={"sheets": len(tables), "engine": "calamine"}
    )


def _ext_xlsx_openpyxl(path: Path) -> ExtractionResult:
    from openpyxl import load_workbook

    wb = load_workbook(filename=str(path), read_only=True, data_only=True)
    tables: list[Tuple[str, List[List[str]]]] = []
    total_rows = 0
    for ws in wb.worksheets:
        rows: list[list[str]] = []
        for row in ws.iter_rows(values_only=True):
            if total_rows >= MAX_ROWS:
                log.warning("extract.xlsx.row_cap", sheet=ws.title, cap=MAX_ROWS)
                break
            rows.append(["" if c is None else str(c) for c in row])
            total_rows += 1
        if rows:
            tables.append((ws.title, rows))
        if total_rows >= MAX_ROWS:
            break
    return ExtractionResult(
        mode="tabular", tables=tables, meta={"sheets": len(tables), "engine": "openpyxl"}
    )


def _ext_csv(path: Path) -> ExtractionResult:
    # Read bytes first so we can reject binary files masquerading as CSV
    # (a NUL-heavy file would otherwise be ingested as garbage text).
    raw = path.read_bytes()
    if b"\x00" in raw[:4096]:
        raise ValueError("File contains NUL bytes; not a valid CSV/text file.")
    text = raw.decode("utf-8", errors="replace")
    reader = csv.reader(io.StringIO(text))
    rows: list[list[str]] = []
    for i, row in enumerate(reader):
        if i >= MAX_ROWS:
            log.warning("extract.csv.row_cap", path=str(path), cap=MAX_ROWS)
            break
        rows.append([c for c in row])
    return ExtractionResult(mode="tabular", tables=[(path.stem, rows)])


def _ext_text(path: Path) -> ExtractionResult:
    raw = path.read_bytes()
    if b"\x00" in raw[:4096]:
        raise ValueError("File contains NUL bytes; not a valid text file.")
    text = raw.decode("utf-8", errors="replace")
    return ExtractionResult(mode="prose", text=_cap_text(text))


def _ext_html(path: Path) -> ExtractionResult:
    from html.parser import HTMLParser

    class _Stripper(HTMLParser):
        def __init__(self) -> None:
            super().__init__()
            self._buf: list[str] = []
            self._skip = 0

        def handle_starttag(self, tag: str, attrs) -> None:  # noqa: ARG002
            if tag in {"script", "style"}:
                self._skip += 1

        def handle_endtag(self, tag: str) -> None:
            if tag in {"script", "style"} and self._skip:
                self._skip -= 1

        def handle_data(self, data: str) -> None:
            if not self._skip and data.strip():
                self._buf.append(data)

    raw = path.read_bytes()
    if b"\x00" in raw[:4096]:
        raise ValueError("File contains NUL bytes; not a valid HTML file.")
    text = raw.decode("utf-8", errors="replace")[:MAX_HTML_CHARS]
    s = _Stripper()
    s.feed(text)
    return ExtractionResult(mode="prose", text="\n".join(s._buf))


def _ext_doc(path: Path) -> ExtractionResult:
    """Legacy binary .doc is not supported.

    We accept the extension at upload (so the UI can tell the user to
    convert) but extraction fails with a clear, actionable message
    rather than a confusing KeyError deep in the pipeline.
    """
    raise ValueError(
        "Legacy .doc files are not supported. Please convert to .docx "
        "(or PDF) and re-upload."
    )


_EXTRACTORS = {
    "pdf": _ext_pdf,
    "docx": _ext_docx,
    "xlsx": _ext_xlsx,
    "csv": _ext_csv,
    "txt": _ext_text,
    "md": _ext_text,
    "html": _ext_html,
    "htm": _ext_html,
    "doc": _ext_doc,
}


def extract(path: Path) -> ExtractionResult:
    """Dispatch to the correct extractor based on file extension.

    C-3 — every result passes through :func:`sanitize_for_context`
    on the way out. The sanitization is applied to ``text`` (prose
    extractors) **and** to every cell of every table row in
    ``tables`` (tabular extractors). A cell value that contains
    the orchestrator's fence delimiters is scrubbed before it
    reaches the chunker; the LLM never sees the raw text.
    """
    ext = path.suffix.lower().lstrip(".")
    if ext not in settings.ALLOWED_UPLOAD_EXTS:
        raise ValueError(f"Unsupported file type: .{ext}")
    fn = _EXTRACTORS.get(ext)
    if fn is None:
        raise ValueError(f"No extractor registered for .{ext}")
    log.info("extract.start", path=str(path), ext=ext)
    result = fn(path)
    # C-3: sanitize the prose path. This is the common case for
    # PDF/DOCX/TXT/HTML; tabular extractors sanitize per-cell below.
    if result.text and needs_sanitizing(result.text):
        result.text = sanitize_for_context(result.text)
    # C-3: sanitize every cell in the tabular path. We mutate
    # the row in place; the chunker reads from the same objects.
    if result.tables:
        result.tables = [
            (sheet_name, _sanitize_rows(rows)) for sheet_name, rows in result.tables
        ]
    log.info(
        "extract.done",
        path=str(path),
        mode=result.mode,
        chars=len(result.text),
        tables=len(result.tables),
    )
    return result