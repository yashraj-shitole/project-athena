"""Chunker for both prose and tabular inputs.

Prose: sentence-boundary aware, target ~300 tokens, ~50 overlap.
Tabular: groups rows into chunks whose combined size lands near the
         prose target. The header row is repeated in every chunk so
         each row's context is preserved.

Two entry points:
  * ``chunk(result)`` — returns a list. The original API; kept as a
    thin wrapper over the generator for back-compat with tests and
    any future caller that wants the full list in one go.
  * ``iter_chunks(result)`` — yields chunks one at a time. Use this
    from the pipeline so each batch's text can be released as soon as
    the encoder has consumed it; the previous list-based flow
    materialised the entire corpus in memory before any embedding
    work began.

Both produce the *same* chunks in the *same* order — ``chunk`` is
literally ``list(iter_chunks(...))``. The pipeline is being moved
to the generator; existing callers of ``chunk`` (and the per-chunk
sanity tests) are unchanged.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Iterator, List, Optional, Tuple

from app.core.config import settings
from app.services.ingestion.extractors import ExtractionResult
from app.services.text import _ENCODER, clean_text, count_tokens, sentence_spans


@dataclass
class Chunk:
    content: str
    page_number: Optional[int] = None
    row_range: Optional[Tuple[int, int]] = None
    char_start: Optional[int] = None
    char_end: Optional[int] = None
    meta: dict = field(default_factory=dict)


def _split_oversize(sentence: str, n_tokens: int, target: int) -> List[Tuple[str, int]]:
    """Split one sentence that alone exceeds ``target`` tokens.

    Text without sentence punctuation (a PDF table, a code listing, a
    run of bullet points) arrives as one huge "sentence". Kept whole it
    becomes a chunk far past the encoder's window, and everything after
    the first ~256 tokens is never embedded. Cut it into ``target``-token
    windows on token boundaries instead.
    """
    if n_tokens <= target:
        return [(sentence, n_tokens)]
    ids = _ENCODER.encode(sentence, disallowed_special=())
    out: list[tuple[str, int]] = []
    for start in range(0, len(ids), target):
        piece = _ENCODER.decode(ids[start : start + target]).strip()
        if piece:
            out.append((piece, min(target, len(ids) - start)))
    return out


def _pack_sentences(
    sentences: List[str], target: int, overlap: int
) -> List[List[str]]:
    """Greedy pack sentences into buckets of at most ~``target`` tokens.

    ``overlap`` is a token budget: each new bucket starts with the
    trailing sentences of the previous one whose combined size fits in
    ``overlap`` tokens (``CHUNK_OVERLAP_TOKENS``, documented as tokens).

    Every sentence is token-counted exactly once. The previous version
    treated ``overlap`` as a *sentence* count, so with the default of 50
    each bucket carried up to 50 earlier sentences forward: chunks grew
    to ~3x the target, the text was repeated ~40x across chunks, and
    most of each chunk sat past the encoder's window.
    """
    return [[s for s, _ in b] for b in _pack_counted(
        [(s, max(1, count_tokens(s))) for s in sentences], target, overlap
    )]


def _pack_counted(
    items: List[Tuple[str, int]], target: int, overlap: int
) -> List[List[Tuple[str, int]]]:
    if not items:
        return []
    buckets: list[list[tuple[str, int]]] = []
    cur: list[tuple[str, int]] = []
    cur_tokens = 0
    for item in items:
        s_tokens = item[1]
        if cur and cur_tokens + s_tokens > target:
            buckets.append(cur)
            tail: list[tuple[str, int]] = []
            tail_tokens = 0
            if overlap > 0:
                for prev in reversed(cur):
                    if tail_tokens + prev[1] > overlap:
                        break
                    tail.insert(0, prev)
                    tail_tokens += prev[1]
                # Never let the carried tail plus the new sentence
                # overflow the target on its own.
                while tail and tail_tokens + s_tokens > target:
                    tail_tokens -= tail.pop(0)[1]
            cur = tail
            cur_tokens = tail_tokens
        # Keep the caller's tuple itself (not a copy): callers map a
        # bucket back to its source offsets by object identity.
        cur.append(item)
        cur_tokens += s_tokens
    if cur:
        buckets.append(cur)
    return buckets


def iter_prose_chunks(text: str) -> Iterator[Chunk]:
    """Sentence-aware prose chunker, streaming.

    Sentences are located once with their character offsets, so each
    chunk's ``char_start``/``char_end`` point at the exact span in the
    cleaned text (the old ``find()`` walk lost the start of overlapped
    chunks). A sentence longer than the target is split on token
    boundaries so no text falls outside the encoder's window.
    """
    cleaned = clean_text(text)
    if not cleaned:
        return
    spans = sentence_spans(cleaned)
    if not spans:
        yield Chunk(content=cleaned)
        return
    target = settings.CHUNK_TARGET_TOKENS
    overlap = settings.CHUNK_OVERLAP_TOKENS

    # Each sentence is token-counted exactly once (the old packer
    # re-counted the carried-over tail on every bucket).
    sentences = [cleaned[a:b] for a, b in spans]
    encode = _ENCODER.encode_ordinary
    counts = [max(1, len(encode(s))) for s in sentences]

    items: list[tuple[str, int]] = []
    starts: list[int | None] = []
    for (a, _b), sent, n in zip(spans, sentences, counts):
        pieces = _split_oversize(sent, n, target)
        items.extend(pieces)
        # Exact offsets only for whole sentences; split pieces are
        # re-decoded and may not match the source byte for byte.
        starts.extend([a] if len(pieces) == 1 else [None] * len(pieces))
    start_of = {id(it): st for it, st in zip(items, starts)}

    for idx, bucket in enumerate(_pack_counted(items, target, overlap)):
        body = " ".join(s for s, _ in bucket)
        start = start_of.get(id(bucket[0]))
        yield Chunk(
            content=body,
            char_start=start,
            char_end=start + len(body) if start is not None else None,
            meta={"index": idx},
        )


def _row_tokens(row: List[str]) -> int:
    return max(1, len(_ENCODER.encode_ordinary("\t".join(row))))


def iter_tabular_chunks(tables: List[Tuple[str, List[List[str]]]]) -> Iterator[Chunk]:
    """Row-grouping tabular chunker, streaming. Each chunk = header + N rows."""
    target = settings.CHUNK_TARGET_TOKENS
    for sheet, rows in tables:
        if not rows:
            continue
        header, *body = rows
        if not header:
            continue
        header_line = "\t".join(header)
        header_tokens = _row_tokens(header)
        cur: list[list[str]] = []
        cur_tokens = header_tokens
        # `chunk_index` is the position of this chunk within the
        # whole document, not just within the sheet — but we can't
        # know that without a single counter, which only the caller
        # can supply. We emit `meta={"sheet": sheet}` and let the
        # caller set "index" if it needs the global position.
        for ridx, row in enumerate(body):
            r_tokens = _row_tokens(row)
            if cur and cur_tokens + r_tokens > target:
                yield Chunk(
                    content="\n".join([header_line] + ["\t".join(r) for r in cur]),
                    row_range=(ridx - len(cur), ridx - 1),
                    meta={"sheet": sheet},
                )
                cur = []
                cur_tokens = header_tokens
            cur.append(row)
            cur_tokens += r_tokens
        if cur:
            yield Chunk(
                content="\n".join([header_line] + ["\t".join(r) for r in cur]),
                row_range=(len(body) - len(cur), len(body) - 1),
                meta={"sheet": sheet},
            )


def iter_chunks(result: ExtractionResult) -> Iterator[Chunk]:
    """Top-level streaming chunker, dispatched on extraction mode."""
    if result.mode == "tabular":
        return iter_tabular_chunks(result.tables)
    return iter_prose_chunks(result.text)


def chunk(result: ExtractionResult) -> List[Chunk]:
    """Materialise every chunk at once. Use `iter_chunks` from the
    pipeline; this exists for tests and any future caller that
    genuinely needs the list."""
    return list(iter_chunks(result))


def chunk_prose(text: str) -> List[Chunk]:
    """Sentence-aware prose chunker (list form)."""
    return list(iter_prose_chunks(text))


def chunk_tabular(tables: List[Tuple[str, List[List[str]]]]) -> List[Chunk]:
    """Row-grouping chunker (list form). Each chunk = header + N rows."""
    return list(iter_tabular_chunks(tables))
