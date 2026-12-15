"""Repeatable benchmark for the document parsing pipeline (no database).

Runs the real ``ingest_document`` (extract -> chunk -> embed -> keywords)
over a fixed set of generated sample files, one per supported format,
with the database writes stubbed out. That isolates the parsing and
encoding work from Postgres, so the numbers compare cleanly between
branches on any machine.

Usage (from ``backend/``)::

    python -m tests.perf.parsing_bench                 # all samples
    python -m tests.perf.parsing_bench --only pdf_small,csv_large
    python -m tests.perf.parsing_bench --runs 3 --json out.json
    python -m tests.perf.parsing_bench --dump-text dir  # extracted text per sample

Making the PDF samples needs ``reportlab`` (``pip install reportlab``);
it is a benchmark-only dependency and not in requirements.txt.

Samples are generated deterministically (seeded pseudo-English prose,
seeded tables) into a temp dir, so two runs on two branches parse the
same bytes. Each sample runs ``--runs`` times; the table shows medians.

The model is warmed up once before the first sample. In-process
embedding caches are cleared before every run, so the numbers show a
first-time upload; ``--warm`` keeps them, which shows a re-upload of
the same file.
"""
from __future__ import annotations

import argparse
import asyncio
import csv
import io
import json
import os
import random
import statistics
import sys
import tempfile
import time
import uuid
from contextlib import ExitStack
from dataclasses import dataclass, field
from pathlib import Path
from types import SimpleNamespace
from typing import Callable
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

os.environ.setdefault("ATHENA_DATABASE_URL", "sqlite+aiosqlite:///:memory:")
os.environ.setdefault("ATHENA_REDIS_URL", "redis://localhost:6379/0")
os.environ.setdefault("ATHENA_OLLAMA_URL", "http://localhost:11434")
os.environ.setdefault("ATHENA_JWT_SECRET", "bench-secret-32-bytes-or-more-please!")
os.environ.setdefault(
    "ATHENA_STORAGE_DIR", str(Path(tempfile.gettempdir()) / f"athena-bench-{os.getpid()}")
)
if "ATHENA_CONNECTOR_KEY" not in os.environ:
    from cryptography.fernet import Fernet

    os.environ["ATHENA_CONNECTOR_KEY"] = Fernet.generate_key().decode()

# A pytest run must not collect this as a test module.
__test__ = False


# ---------------------------------------------------------------------
# Deterministic sample generation
# ---------------------------------------------------------------------

_WORDS = """
the of and to in is that for it as with was on be by this are from at or
an have not which but all they were their one has more been there when
will would can some what about into only other new time could these two
may then first any like over such our even most made after also did many
before must through back years where much your way well down should
because each just those people how too little state good very make world
still own see men work long here get both between life being under never
day same another know while last might great old year off come since
against go came right used take three himself few house use during
without again place around however home small found thought went say part
once general high upon school every does got united left number course
war until always away something fact though water less public put think
almost hand enough far took head yet government system better set told
nothing night end why called didn eyes find going look asked later point
knew city next program business give group toward young days let room
president side social given present several order national possible rather
second face per among form important often things looked early white case
john become large big need four within felt along children saw best church
ever least power development light thought family interest want members
mind country area others done turned although open god service problem
certain kind different thus began door help means sense whole matter
perhaps itself york times law human line above name example action company
hands local show whether five history gave today either act feet across
taken past quite anything seen having death week experience body word half
really field am car words already themselves information tell together
college shall money period held keep sure free seems real behind cannot
miles political air question making office brought whose special heard
major problems ago became federal moment study available known result street
economic boy position reason change south board individual job areas society
west close turn love community true court force full seem policy control
level data analysis model network service customer invoice contract revenue
quarterly report pipeline embedding retrieval vector database index query
latency throughput security compliance audit document parsing extraction
""".split()


def _zipf_words(rng: random.Random, n: int) -> list[str]:
    weights = [1.0 / (i + 1) ** 0.9 for i in range(len(_WORDS))]
    return rng.choices(_WORDS, weights=weights, k=n)


def _sentence(rng: random.Random) -> str:
    words = _zipf_words(rng, rng.randint(8, 24))
    words[0] = words[0].capitalize()
    return " ".join(words) + rng.choice([".", ".", ".", "?", "!"])


def _paragraph(rng: random.Random) -> str:
    return " ".join(_sentence(rng) for _ in range(rng.randint(3, 7)))


def _paragraphs(seed: int, n: int) -> list[str]:
    rng = random.Random(seed)
    return [_paragraph(rng) for _ in range(n)]


def _rows(seed: int, n: int) -> list[list[str]]:
    rng = random.Random(seed)
    regions = ["north", "south", "east", "west", "central"]
    products = [f"{a} {b}" for a in _WORDS[300:330] for b in ("pro", "lite", "max")]
    out = [["order_id", "date", "region", "product", "units", "unit_price", "customer", "notes"]]
    for i in range(n):
        out.append([
            f"ORD-{100000 + i}",
            f"2026-{rng.randint(1, 12):02d}-{rng.randint(1, 28):02d}",
            rng.choice(regions),
            rng.choice(products),
            str(rng.randint(1, 500)),
            f"{rng.uniform(1, 999):.2f}",
            " ".join(_zipf_words(rng, 2)).title(),
            " ".join(_zipf_words(rng, rng.randint(3, 9))),
        ])
    return out


def _make_txt(path: Path, paragraphs: int, seed: int) -> None:
    path.write_text("\n\n".join(_paragraphs(seed, paragraphs)), encoding="utf-8")


def _make_md(path: Path, paragraphs: int, seed: int) -> None:
    paras = _paragraphs(seed, paragraphs)
    lines = []
    for i, p in enumerate(paras):
        if i % 6 == 0:
            lines.append(f"## Section {i // 6 + 1}")
        lines.append(p)
    path.write_text("\n\n".join(lines), encoding="utf-8")


def _make_html(path: Path, paragraphs: int, seed: int) -> None:
    paras = _paragraphs(seed, paragraphs)
    body = "\n".join(
        f"<section><h2>Part {i}</h2><p>{p}</p><script>var x{i}=1;</script></section>"
        for i, p in enumerate(paras)
    )
    path.write_text(
        f"<html><head><style>p{{color:red}}</style></head><body>{body}</body></html>",
        encoding="utf-8",
    )


def _make_csv(path: Path, rows: int, seed: int) -> None:
    buf = io.StringIO()
    csv.writer(buf).writerows(_rows(seed, rows))
    path.write_text(buf.getvalue(), encoding="utf-8")


def _make_xlsx(path: Path, rows: int, seed: int) -> None:
    from openpyxl import Workbook

    wb = Workbook(write_only=True)
    data = _rows(seed, rows)
    half = len(data) // 2
    for name, chunk in (("Orders A", data[:half]), ("Orders B", [data[0]] + data[half:])):
        ws = wb.create_sheet(name)
        for r in chunk:
            ws.append([float(c) if c.replace(".", "", 1).isdigit() else c for c in r])
    wb.save(path)


def _make_docx(path: Path, paragraphs: int, seed: int, tables: int = 4) -> None:
    from docx import Document

    doc = Document()
    paras = _paragraphs(seed, paragraphs)
    rows = _rows(seed + 1, 12 * tables)
    per = max(1, len(paras) // (tables + 1))
    for i, p in enumerate(paras):
        if i % 8 == 0:
            doc.add_heading(f"Chapter {i // 8 + 1}", level=1)
        doc.add_paragraph(p)
        if tables and i and i % per == 0:
            t = doc.add_table(rows=0, cols=4)
            start = 1 + 12 * (i // per - 1)
            for r in [rows[0]] + rows[start : start + 11]:
                cells = t.add_row().cells
                for j in range(4):
                    cells[j].text = r[j + 2]
    doc.save(path)


def _make_pdf(path: Path, paragraphs: int, seed: int) -> None:
    from reportlab.lib.pagesizes import A4
    from reportlab.lib.styles import getSampleStyleSheet
    from reportlab.platypus import Paragraph, SimpleDocTemplate, Spacer

    styles = getSampleStyleSheet()
    story = []
    for i, p in enumerate(_paragraphs(seed, paragraphs)):
        if i % 10 == 0:
            story.append(Paragraph(f"Chapter {i // 10 + 1}", styles["Heading2"]))
        story.append(Paragraph(p, styles["BodyText"]))
        story.append(Spacer(1, 6))
    SimpleDocTemplate(str(path), pagesize=A4).build(story)


@dataclass
class Sample:
    label: str
    filename: str
    make: Callable[[Path], None]


SAMPLES: list[Sample] = [
    Sample("txt_small", "note.txt", lambda p: _make_txt(p, 6, 1)),
    Sample("md_medium", "guide.md", lambda p: _make_md(p, 300, 2)),
    Sample("html_medium", "page.html", lambda p: _make_html(p, 300, 3)),
    Sample("pdf_small", "brief.pdf", lambda p: _make_pdf(p, 60, 4)),
    Sample("pdf_large", "manual.pdf", lambda p: _make_pdf(p, 1200, 5)),
    Sample("docx_medium", "handbook.docx", lambda p: _make_docx(p, 400, 6)),
    Sample("xlsx_medium", "orders.xlsx", lambda p: _make_xlsx(p, 10_000, 7)),
    Sample("csv_large", "orders.csv", lambda p: _make_csv(p, 30_000, 8)),
]


def build_samples(directory: Path, only: set[str] | None = None) -> dict[str, Path]:
    directory.mkdir(parents=True, exist_ok=True)
    out: dict[str, Path] = {}
    for s in SAMPLES:
        if only and s.label not in only:
            continue
        path = directory / s.filename
        if not path.exists():
            s.make(path)
        out[s.label] = path
    return out


# ---------------------------------------------------------------------
# Harness
# ---------------------------------------------------------------------


@dataclass
class RunResult:
    label: str
    size_bytes: int
    chunks: int = 0
    stages_ms: dict = field(default_factory=dict)
    total_ms: float = 0.0
    peak_rss_mb: float = 0.0


def _rss_mb() -> float:
    try:
        import resource

        return resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024.0
    except Exception:  # noqa: BLE001
        return 0.0


async def _run_once(label: str, path: Path) -> RunResult:
    from app.services.ingestion import pipeline

    marks: dict[str, float] = {}
    payloads: dict[str, dict] = {}

    async def cb(event: str, payload: dict) -> None:
        marks.setdefault(event, time.perf_counter())
        payloads[event] = payload

    async def _noop(*_a, **_k):
        return None

    doc = SimpleNamespace(
        id=uuid.uuid4(), user_id=uuid.uuid4(), started_at=None, processed_at=None
    )
    session = SimpleNamespace(commit=_noop, rollback=_noop, execute=_noop)
    with ExitStack() as stack:
        for name in (
            "mark_document_status",
            "mark_document_progress",
            "delete_existing_chunks",
            "set_ingest_bulk_load_gucs",
            "copy_chunks",
            "finalize_indexing",
        ):
            stack.enter_context(patch.object(pipeline.store, name, _noop))
        stack.enter_context(patch.object(pipeline, "set_rls_user", _noop))
        t0 = time.perf_counter()
        chunks = await pipeline.ingest_document(
            session, document=doc, file_path=path, status_cb=cb
        )
        t1 = time.perf_counter()

    def span(a: str, b: str) -> float:
        return (marks[b] - marks[a]) * 1000 if a in marks and b in marks else 0.0

    done = payloads.get("indexed", {})
    return RunResult(
        label=label,
        size_bytes=path.stat().st_size,
        chunks=chunks,
        stages_ms={
            "extract": span("processing", "extracted"),
            "chunk": span("extracted", "chunked"),
            "embed+keywords": span("chunked", "embedded"),
            "embed": float(done.get("embed_ms", 0)),
            "keywords": float(done.get("keyword_ms", 0)),
        },
        total_ms=(t1 - t0) * 1000,
        peak_rss_mb=_rss_mb(),
    )


def _clear_caches() -> None:
    try:
        from app.services import embedding

        clear = getattr(embedding, "clear_caches", None)
        if clear:
            clear()
    except Exception:  # noqa: BLE001
        pass


def _fmt_size(n: int) -> str:
    return f"{n / 1024:.0f} KB" if n < 1024 * 1024 else f"{n / 1024 / 1024:.1f} MB"


def format_table(results: dict[str, list[RunResult]]) -> str:
    head = "| sample | size | chunks | extract | chunk | embed | keywords | total | peak RSS |"
    lines = [head, "|" + "---|" * 9]
    for label, runs in results.items():
        med = lambda f: statistics.median(f(r) for r in runs)  # noqa: E731
        lines.append(
            f"| {label} | {_fmt_size(runs[0].size_bytes)} | {runs[0].chunks} "
            f"| {med(lambda r: r.stages_ms['extract']):.0f} "
            f"| {med(lambda r: r.stages_ms['chunk']):.0f} "
            f"| {med(lambda r: r.stages_ms['embed']):.0f} "
            f"| {med(lambda r: r.stages_ms['keywords']):.0f} "
            f"| {med(lambda r: r.total_ms):.0f} "
            f"| {max(r.peak_rss_mb for r in runs):.0f} MB |"
        )
    return "\n".join(lines)


async def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--only", default="", help="comma-separated sample labels")
    ap.add_argument("--runs", type=int, default=3)
    ap.add_argument("--samples-dir", default="")
    ap.add_argument("--json", default="")
    ap.add_argument("--warm", action="store_true", help="keep embedding caches between runs (re-upload case)")
    ap.add_argument("--dump-text", default="", help="write extracted text per sample here")
    args = ap.parse_args(argv)

    only = {s for s in args.only.split(",") if s} or None
    sdir = Path(args.samples_dir) if args.samples_dir else Path(tempfile.gettempdir()) / "athena-bench-samples"
    samples = build_samples(sdir, only)

    if args.dump_text:
        from app.services.ingestion.extractors import extract

        out = Path(args.dump_text)
        out.mkdir(parents=True, exist_ok=True)
        for label, path in samples.items():
            r = extract(path)
            text = r.text if r.mode == "prose" else "\n".join(
                f"## {name}\n" + "\n".join("\t".join(row) for row in rows)
                for name, rows in r.tables
            )
            (out / f"{label}.txt").write_text(text, encoding="utf-8")
        print(f"wrote extracted text for {len(samples)} samples to {out}")
        return 0

    # One model warm-up (pays the load cost), not one per sample: a
    # per-sample warm-up would pre-fill the caches and hide the cost of
    # a first-time upload.
    from app.services.embedding import encode

    encode(["warm up the encoder", "and its tokenizer"])

    results: dict[str, list[RunResult]] = {}
    for label, path in samples.items():
        _clear_caches()
        runs = []
        for _ in range(args.runs):
            if not args.warm:
                _clear_caches()
            runs.append(await _run_once(label, path))
        results[label] = runs
        print(f"{label}: {statistics.median(r.total_ms for r in runs):.0f} ms", flush=True)

    print()
    print(format_table(results))
    if args.json:
        Path(args.json).write_text(
            json.dumps(
                {k: [r.__dict__ for r in v] for k, v in results.items()}, indent=2
            )
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
