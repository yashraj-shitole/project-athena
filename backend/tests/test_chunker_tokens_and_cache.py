"""Chunk size, token overlap and offsets; and the embedding vector cache.

``CHUNK_OVERLAP_TOKENS`` is documented as a token budget. These tests
pin that down (it used to be read as a sentence count, which made every
chunk ~3x the target and repeated the text ~40x), and check that no
chunk runs past the target and that ``char_start``/``char_end`` point
at the chunk's real span in the cleaned text.
"""
from __future__ import annotations

import random

import numpy as np
import pytest

from app.core.config import settings
from app.services import embedding
from app.services.embedding import VectorCache, encode_with_cache, text_digest
from app.services.ingestion import chunker
from app.services.text import clean_text, count_tokens, sentence_spans, split_sentences


def _prose(n_sentences: int, seed: int = 3) -> str:
    rng = random.Random(seed)
    words = (
        "athena parses every document then splits the text into chunks "
        "that the encoder turns into vectors for search across pages"
    ).split()
    out = []
    for i in range(n_sentences):
        body = " ".join(rng.choice(words) for _ in range(rng.randint(6, 22)))
        out.append(f"Sentence {i} says {body}.")
    return " ".join(out)


@pytest.fixture
def small_chunks(monkeypatch):
    monkeypatch.setattr(settings, "chunk_size_tokens", 120, raising=False)
    monkeypatch.setattr(settings, "chunk_overlap_tokens", 30, raising=False)
    assert settings.CHUNK_TARGET_TOKENS == 120
    assert settings.CHUNK_OVERLAP_TOKENS == 30


# --- sentence_spans -------------------------------------------------------


@pytest.mark.parametrize(
    "text",
    [
        "",
        "One.",
        "One. Two! Three? Four",
        "  Leading space.   Trailing space.  ",
        "No end punctuation at all",
        "Dots inside 3.14 and e.g. abbreviations. Next one.",
        "Line\nbreak. Then\n\nmore.",
    ],
)
def test_sentence_spans_match_split_sentences(text):
    spans = sentence_spans(text)
    assert [text[a:b] for a, b in spans] == split_sentences(text)


# --- Prose chunk size and overlap ---------------------------------------


def test_chunks_stay_within_target(small_chunks):
    chunks = chunker.chunk_prose(_prose(400))
    assert len(chunks) > 5
    # Sentences are counted one by one; joined with spaces the tokenizer
    # can merge a few tokens differently, so allow a small margin.
    assert max(count_tokens(c.content) for c in chunks) <= 120 * 1.1


def test_overlap_is_a_token_budget(small_chunks):
    text = _prose(400)
    chunks = chunker.chunk_prose(text)
    total = sum(count_tokens(c.content) for c in chunks)
    # With 30 of every ~120 tokens repeated, text grows by well under 2x.
    assert total < 1.6 * count_tokens(clean_text(text))
    # Consecutive chunks do share some text (the overlap is not zero).
    shared = sum(
        1
        for a, b in zip(chunks, chunks[1:])
        if split_sentences(b.content)[0] in a.content
    )
    assert shared >= len(chunks) // 2


def test_zero_overlap_partitions_the_text(small_chunks, monkeypatch):
    monkeypatch.setattr(settings, "chunk_overlap_tokens", 0, raising=False)
    text = _prose(200)
    chunks = chunker.chunk_prose(text)
    assert " ".join(c.content for c in chunks) == " ".join(
        split_sentences(clean_text(text))
    )


def test_every_sentence_is_kept_in_order(small_chunks):
    text = _prose(300)
    want = split_sentences(clean_text(text))
    seen: list[str] = []
    for c in chunker.chunk_prose(text):
        for s in split_sentences(c.content):
            if s not in seen:
                seen.append(s)
    assert seen == want


def test_char_offsets_point_at_the_chunk(small_chunks):
    cleaned = clean_text(_prose(300))
    chunks = chunker.chunk_prose(cleaned)
    for c in chunks:
        assert c.char_start is not None
        span = cleaned[c.char_start : c.char_end]
        # Sentences in the source are separated by single spaces here,
        # so the span is the chunk text exactly.
        assert span == c.content


def test_oversize_sentence_is_split_on_tokens(small_chunks):
    # No sentence punctuation: one giant "sentence" (a PDF table, say).
    blob = " ".join(f"cell{i}" for i in range(2000))
    chunks = chunker.chunk_prose(blob)
    assert len(chunks) > 1
    assert max(count_tokens(c.content) for c in chunks) <= 120 * 1.1
    joined = " ".join(c.content for c in chunks)
    for i in (0, 999, 1999):
        assert f"cell{i}" in joined


def test_short_text_is_one_chunk():
    chunks = chunker.chunk_prose("Just one short sentence.")
    assert [c.content for c in chunks] == ["Just one short sentence."]
    assert chunks[0].char_start == 0


# --- VectorCache / encode_with_cache ------------------------------------


class _CountingEncoder:
    def __init__(self):
        self.calls: list[list[str]] = []

    def __call__(self, texts, normalize):
        self.calls.append(list(texts))
        out = np.zeros((len(texts), settings.EMBED_DIM), dtype=np.float32)
        for i, t in enumerate(texts):
            out[i, hash(t) % settings.EMBED_DIM] = 1.0
        return out


def test_encode_with_cache_dedupes_and_reuses():
    cache = VectorCache(lambda: 100)
    enc = _CountingEncoder()
    a = encode_with_cache(["x", "y", "x", "z"], cache=cache, encoder=enc)
    assert enc.calls == [["x", "y", "z"]]
    assert np.array_equal(a[0], a[2])
    b = encode_with_cache(["z", "w", "x"], cache=cache, encoder=enc)
    assert enc.calls[1] == ["w"]
    assert np.array_equal(b[0], a[3]) and np.array_equal(b[2], a[0])
    assert cache.hits == 2


def test_encode_with_cache_off_still_dedupes():
    cache = VectorCache(lambda: 0)
    enc = _CountingEncoder()
    out = encode_with_cache(["a", "a", "b"], cache=cache, encoder=enc)
    assert enc.calls == [["a", "b"]]
    assert out.shape == (3, settings.EMBED_DIM)
    assert len(cache) == 0


def test_cache_is_lru_and_bounded():
    cache = VectorCache(lambda: 2)
    enc = _CountingEncoder()
    encode_with_cache(["a", "b"], cache=cache, encoder=enc)
    encode_with_cache(["a"], cache=cache, encoder=enc)  # a is now newest
    encode_with_cache(["c"], cache=cache, encoder=enc)  # evicts b
    assert len(cache) == 2
    encode_with_cache(["a", "b"], cache=cache, encoder=enc)
    assert enc.calls[-1] == ["b"]


def test_cached_rows_are_read_only():
    cache = VectorCache(lambda: 10)
    encode_with_cache(["a"], cache=cache, encoder=_CountingEncoder())
    (row,) = cache.get_many(["a"])
    with pytest.raises(ValueError):
        row[0] = 5.0


def test_custom_keys_and_empty_input():
    cache = VectorCache(lambda: 10)
    enc = _CountingEncoder()
    keys = [text_digest("same"), text_digest("same")]
    out = encode_with_cache(["same", "same"], cache=cache, keys=keys, encoder=enc)
    assert enc.calls == [["same"]] and out.shape[0] == 2
    empty = encode_with_cache([], cache=cache, encoder=enc)
    assert empty.shape == (0, settings.EMBED_DIM)


def test_text_digest_depends_on_model(monkeypatch):
    d1 = text_digest("hello")
    monkeypatch.setattr(settings, "embedding_model_name", "other-model", raising=False)
    if settings.EMBED_MODEL_NAME != "other-model":
        pytest.skip("model name is not overridable here")
    assert text_digest("hello") != d1


def test_clear_caches_empties_both():
    embedding.phrase_cache.put_many(["p"], np.zeros((1, settings.EMBED_DIM)))
    embedding.chunk_cache.put_many(["c"], np.zeros((1, settings.EMBED_DIM)))
    embedding.clear_caches()
    assert len(embedding.phrase_cache) == 0 and len(embedding.chunk_cache) == 0
