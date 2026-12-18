"""Embedding model singleton + helpers.

The model is loaded once per process. Reused by:
- ingestion: chunk embedding
- retrieval: query embedding
- keyword extraction: chunk embedding for cosine-based selection

`SentenceTransformer` is imported lazily so test environments without
torch (or even without sentence-transformers installed) can still
import this module — `get_model()` is what actually needs the heavy
imports, and only at first use.
"""
from __future__ import annotations

import asyncio
import hashlib
import os
import threading
from collections import OrderedDict
from functools import lru_cache
from typing import TYPE_CHECKING, Awaitable, Callable, List, Optional, Sequence

import numpy as np

from app.core.config import settings
from app.core.logging import get_logger

if TYPE_CHECKING:  # pragma: no cover
    from concurrent.futures import ThreadPoolExecutor

    from sentence_transformers import SentenceTransformer

log = get_logger(__name__)

_lock = threading.Lock()
_model: "SentenceTransformer | None" = None

# Whether we've already applied the torch intra-op thread cap for
# parallel encoding. `torch.set_num_threads` is process-global and
# applies to all subsequent torch ops, so we only want to pay the
# (tiny) cost and the side-effect once.
_torch_threads_tuned = False


def resolve_embed_workers() -> int:
    """Resolve the ingestion embedding worker count.

    ``settings.INGEST_EMBED_WORKERS`` is the raw knob; ``0`` means
    auto-pick (min(8, cpu_count)). The result is clamped to >=1.
    """
    raw = settings.INGEST_EMBED_WORKERS
    if raw and raw > 0:
        return raw
    cpu = os.cpu_count() or 4
    return max(1, min(8, cpu))


def tune_torch_threads_for_workers(workers: int) -> None:
    """Cap torch's intra-op thread pool so fanning `workers` concurrent
    encodes across threads doesn't oversubscribe the CPU.

    With the default torch thread count (= cpu_count), running N
    concurrent ``model.encode`` calls spawns N×cpu threads that thrash
    the scheduler and lose the parallel speedup. We cap intra-op
    threads to ``cpu // workers`` (>=1) so the total in-flight threads
    stays ≈ cpu_count. This is process-global and one-shot; it also
    applies to retrieval query encoding afterwards, which is a single
    sentence and barely affected.

    No-op when workers <= 1 (preserve the single-batch, full-thread
    path) or when torch isn't importable (test envs stub the model).
    """
    global _torch_threads_tuned
    if _torch_threads_tuned or workers <= 1 or settings.EMBED_BACKEND == "onnx":
        return
    try:
        import torch

        cpu = os.cpu_count() or workers
        torch.set_num_threads(max(1, cpu // workers))
    except Exception as exc:  # noqa: BLE001
        log.warning("embedding.torch_threads.tune_failed", error=str(exc))
    _torch_threads_tuned = True


class OnnxEncoder:
    """Sentence embeddings on ONNX Runtime, matching sentence-transformers'
    output for a Transformer -> mean pooling -> (L2 normalize) model such
    as all-MiniLM-L6-v2.

    Exposes the subset of ``SentenceTransformer.encode`` this module
    uses, so it can stand in for the torch model. Inputs are sorted by
    length before batching (as sentence-transformers does) so padding
    stays small. ``InferenceSession.run`` is thread-safe, so the
    pipeline's parallel embed workers share one session; intra-op
    threads are split between them the same way as for torch.
    """

    def __init__(self, model_name: str, onnx_file: str) -> None:
        import json

        import onnxruntime as ort
        from tokenizers import Tokenizer

        def fetch(filename: str) -> str:
            local = os.path.join(model_name, filename)
            if os.path.isdir(model_name):
                if not os.path.exists(local):
                    raise FileNotFoundError(local)
                return local
            from huggingface_hub import hf_hub_download

            return hf_hub_download(repo_id=model_name, filename=filename)

        def read_json(filename: str) -> dict:
            try:
                with open(fetch(filename), encoding="utf-8") as fh:
                    data = json.load(fh)
                return data if isinstance(data, dict) else {}
            except Exception:  # noqa: BLE001 — optional file
                return {}

        # Same window sentence-transformers uses: max_seq_length from
        # sentence_bert_config.json (older saves, including the hub's
        # all-MiniLM-L6-v2), else the tokenizer's model_max_length
        # (newer saves), else 256.
        max_len = read_json("sentence_bert_config.json").get("max_seq_length")
        if not max_len:
            tml = read_json("tokenizer_config.json").get("model_max_length")
            if isinstance(tml, (int, float)) and 0 < tml < 100_000:
                max_len = int(tml)
        max_len = int(max_len or 256)
        self.max_seq_length = max_len

        tok = Tokenizer.from_file(fetch("tokenizer.json"))
        tok.enable_truncation(max_length=max_len)
        pad_id = tok.token_to_id("[PAD]")
        tok.enable_padding(pad_id=0 if pad_id is None else pad_id, pad_token="[PAD]")
        self._tok = tok

        opts = ort.SessionOptions()
        opts.graph_optimization_level = ort.GraphOptimizationLevel.ORT_ENABLE_ALL
        cpu = os.cpu_count() or 4
        threads = settings.embedding_threads
        if not threads or threads <= 0:
            threads = cpu // max(1, resolve_embed_workers())
        opts.intra_op_num_threads = max(1, threads)
        opts.inter_op_num_threads = 1
        self._sess = ort.InferenceSession(
            fetch(onnx_file), sess_options=opts, providers=["CPUExecutionProvider"]
        )
        self._inputs = {i.name for i in self._sess.get_inputs()}

    def encode(
        self,
        sentences: Sequence[str],
        batch_size: int = 32,
        convert_to_numpy: bool = True,  # noqa: ARG002 — always numpy
        show_progress_bar: bool = False,  # noqa: ARG002
        normalize_embeddings: bool = False,
    ) -> np.ndarray:
        texts = list(sentences)
        if not texts:
            return np.zeros((0, settings.EMBED_DIM), dtype=np.float32)
        order = sorted(range(len(texts)), key=lambda i: -len(texts[i]))
        out: Optional[np.ndarray] = None
        step = max(1, int(batch_size))
        for start in range(0, len(order), step):
            idx = order[start : start + step]
            enc = self._tok.encode_batch([texts[i] for i in idx])
            ids = np.asarray([e.ids for e in enc], dtype=np.int64)
            mask = np.asarray([e.attention_mask for e in enc], dtype=np.int64)
            feeds = {"input_ids": ids, "attention_mask": mask}
            if "token_type_ids" in self._inputs:
                feeds["token_type_ids"] = np.asarray(
                    [e.type_ids for e in enc], dtype=np.int64
                )
            hidden = self._sess.run(None, feeds)[0]
            m = mask[..., None].astype(np.float32)
            pooled = (hidden * m).sum(axis=1) / np.clip(m.sum(axis=1), 1e-9, None)
            if normalize_embeddings:
                pooled /= np.clip(
                    np.linalg.norm(pooled, axis=1, keepdims=True), 1e-12, None
                )
            if out is None:
                out = np.empty((len(texts), pooled.shape[1]), dtype=np.float32)
            out[idx] = pooled
        return out


def get_model() -> "SentenceTransformer":
    """Lazy, thread-safe model singleton (torch or ONNX Runtime)."""
    global _model
    if _model is None:
        with _lock:
            if _model is None and settings.EMBED_BACKEND == "onnx":
                try:
                    _model = OnnxEncoder(
                        settings.EMBED_MODEL_NAME, settings.embedding_onnx_file
                    )
                    log.info(
                        "embedding.model.load",
                        model=settings.EMBED_MODEL_NAME,
                        backend="onnx",
                        file=settings.embedding_onnx_file,
                    )
                except Exception as exc:  # noqa: BLE001
                    log.warning(
                        "embedding.onnx.unavailable",
                        error=str(exc),
                        fallback="torch",
                    )
            if _model is None:
                # Defer the heavy import to first use so test suites
                # that never embed anything don't pay the cost (and
                # don't crash on environments without torch).
                from sentence_transformers import SentenceTransformer

                log.info(
                    "embedding.model.load",
                    model=settings.EMBED_MODEL_NAME,
                    dim=settings.EMBED_DIM,
                )
                _model = SentenceTransformer(settings.EMBED_MODEL_NAME)
    return _model


def encode(texts: Sequence[str], normalize: bool = True) -> np.ndarray:
    """Encode `texts` into a (N, dim) float32 numpy array.

    Always L2-normalized when `normalize=True` so cosine == dot product
    (which is what `<=>` does in pgvector with `vector_cosine_ops`).
    """
    if not texts:
        return np.zeros((0, settings.EMBED_DIM), dtype=np.float32)
    model = get_model()
    vecs = model.encode(
        list(texts),
        batch_size=32,
        convert_to_numpy=True,
        show_progress_bar=False,
        normalize_embeddings=normalize,
    )
    return vecs.astype(np.float32, copy=False)


# Default batch size for the streaming variant. Matches `encode()`'s
# implicit value so callers see the same memory profile.
_EMBED_BATCH_SIZE = 32


def _encode_one_batch(
    batch: list[str], normalize: bool
) -> np.ndarray:
    """Encode a single batch on the sync model. Runs in a worker thread."""
    model = get_model()
    vecs = model.encode(
        batch,
        batch_size=len(batch) or 1,
        convert_to_numpy=True,
        show_progress_bar=False,
        normalize_embeddings=normalize,
    )
    return vecs.astype(np.float32, copy=False)


async def encode_batched(
    texts: Sequence[str],
    batch_size: int = _EMBED_BATCH_SIZE,
    normalize: bool = True,
    on_batch: Optional[Callable[[int, int], Awaitable[None]]] = None,
) -> np.ndarray:
    """Encode `texts` in batches, reporting progress between each.

    Mirrors `encode()` (L2-normalization, float32 output) but iterates
    batches explicitly so the caller can stream progress to the UI
    (SSE for document ingestion). `on_batch(completed, total)` is
    awaited after each successful batch — making the outer function
    async is the cleanest way to let the event loop run pending SSE
    writes between encodes; the encode itself runs in a worker thread
    to keep the loop free.

    `completed` is the number of batches finished (1-indexed); `total`
    is the total number of batches. The final await fires after the
    last batch with `completed == total`.
    """
    if not texts:
        return np.zeros((0, settings.EMBED_DIM), dtype=np.float32)
    items = list(texts)
    total = (len(items) + batch_size - 1) // batch_size
    out = np.zeros((len(items), settings.EMBED_DIM), dtype=np.float32)
    for i in range(0, len(items), batch_size):
        batch = items[i : i + batch_size]
        # `to_thread` keeps the event loop responsive while the CPU-
        # bound encoder runs. Without this, an SSE write pending in
        # the loop wouldn't be flushed until the whole encode returned.
        vecs = await asyncio.to_thread(_encode_one_batch, batch, normalize)
        out[i : i + len(batch)] = vecs
        completed = (i // batch_size) + 1
        if on_batch is not None:
            await on_batch(completed, total)
    return out


_PHRASE_BATCH = 256
_phrase_pool: Optional["ThreadPoolExecutor"] = None
_phrase_pool_lock = threading.Lock()


def _phrase_executor(workers: int) -> "ThreadPoolExecutor":
    global _phrase_pool
    if _phrase_pool is None:
        with _phrase_pool_lock:
            if _phrase_pool is None:
                from concurrent.futures import ThreadPoolExecutor

                _phrase_pool = ThreadPoolExecutor(
                    max_workers=workers, thread_name_prefix="phrase-encode"
                )
    return _phrase_pool


def _encode_phrase_slice(batch: list[str], normalize: bool) -> np.ndarray:
    vecs = get_model().encode(
        batch,
        batch_size=_PHRASE_BATCH,
        convert_to_numpy=True,
        show_progress_bar=False,
        normalize_embeddings=normalize,
    )
    return np.asarray(vecs, dtype=np.float32)


def encode_phrases(batch: list[str], normalize: bool) -> np.ndarray:
    """Encode short keyword phrases.

    Phrases are a handful of tokens each, so a large batch amortises
    per-call overhead without much padding. Once the embed workers have
    capped each encode's intra-op threads to ``cpu // workers``, one
    encode uses only a slice of the CPU, so a large phrase list is cut
    into ``workers`` length-sorted slices and encoded concurrently (the
    model releases the GIL in the matmul). Output rows match ``batch``.
    """
    n = len(batch)
    workers = resolve_embed_workers()
    if n < 2 * _PHRASE_BATCH or workers <= 1:
        return _encode_phrase_slice(batch, normalize)
    # Length-sorted contiguous slices keep padding low inside each one.
    order = sorted(range(n), key=lambda i: len(batch[i]))
    parts = min(workers, (n + _PHRASE_BATCH - 1) // _PHRASE_BATCH)
    step = (n + parts - 1) // parts
    slices = [order[i : i + step] for i in range(0, n, step)]
    pool = _phrase_executor(workers)
    futures = [
        pool.submit(_encode_phrase_slice, [batch[i] for i in idx], normalize)
        for idx in slices
    ]
    out: Optional[np.ndarray] = None
    for idx, fut in zip(slices, futures):
        vecs = fut.result()
        if out is None:
            out = np.empty((n, vecs.shape[1]), dtype=np.float32)
        out[idx] = vecs
    assert out is not None
    return out


class VectorCache:
    """Thread-safe LRU of embedding vectors.

    Keys are strings: a phrase itself, or a digest of a chunk's text.
    Vectors are stored read-only so a cached row can be handed out
    without a defensive copy.
    """

    def __init__(self, capacity_fn: Callable[[], int]) -> None:
        self._capacity_fn = capacity_fn
        self._data: "OrderedDict[str, np.ndarray]" = OrderedDict()
        self._lock = threading.Lock()
        self.hits = 0
        self.misses = 0

    @property
    def capacity(self) -> int:
        return max(0, int(self._capacity_fn() or 0))

    def __len__(self) -> int:
        return len(self._data)

    def get_many(self, keys: Sequence[str]) -> list[Optional[np.ndarray]]:
        out: list[Optional[np.ndarray]] = []
        with self._lock:
            for k in keys:
                v = self._data.get(k)
                if v is not None:
                    self._data.move_to_end(k)
                    self.hits += 1
                else:
                    self.misses += 1
                out.append(v)
        return out

    def put_many(self, keys: Sequence[str], vecs: np.ndarray) -> None:
        cap = self.capacity
        if cap <= 0:
            return
        with self._lock:
            for k, v in zip(keys, vecs):
                row = np.array(v, dtype=np.float32, copy=True)
                row.setflags(write=False)
                self._data[k] = row
                self._data.move_to_end(k)
            while len(self._data) > cap:
                self._data.popitem(last=False)

    def clear(self) -> None:
        with self._lock:
            self._data.clear()
            self.hits = 0
            self.misses = 0


# Keyword candidate phrases ("revenue", "quarterly report", ...).
phrase_cache = VectorCache(lambda: settings.INGEST_PHRASE_CACHE_SIZE)
# Chunk vectors keyed by a digest of the chunk text.
chunk_cache = VectorCache(lambda: settings.INGEST_CHUNK_CACHE_SIZE)


def clear_caches() -> None:
    """Drop every cached vector (benchmarks, tests, model swaps)."""
    phrase_cache.clear()
    chunk_cache.clear()


def text_digest(text: str) -> str:
    """Stable key for a chunk's text (model name folded in, so a model
    change never serves a stale vector)."""
    h = hashlib.blake2b(digest_size=20)
    h.update(settings.EMBED_MODEL_NAME.encode("utf-8"))
    h.update(b"\x00")
    h.update(text.encode("utf-8", "surrogatepass"))
    return h.hexdigest()


def encode_with_cache(
    texts: Sequence[str],
    *,
    cache: VectorCache,
    keys: Optional[Sequence[str]] = None,
    encoder: Optional[Callable[[list[str], bool], np.ndarray]] = None,
    normalize: bool = True,
) -> np.ndarray:
    """Encode ``texts`` through ``cache``: duplicates inside the call are
    encoded once, cached rows are reused, and only the remaining unique
    misses reach the model (in one call). Output rows line up with
    ``texts``. ``keys`` defaults to the texts themselves."""
    n = len(texts)
    if n == 0:
        return np.zeros((0, settings.EMBED_DIM), dtype=np.float32)
    keys = list(keys) if keys is not None else list(texts)
    enc = encoder or _encode_one_batch
    text_of: dict[str, str] = {}
    for k, t in zip(keys, texts):
        text_of.setdefault(k, t)
    unique_keys = list(text_of)
    if cache.capacity <= 0:
        # Cache off: still collapse duplicates within the call.
        pos = {k: i for i, k in enumerate(unique_keys)}
        vecs = np.asarray(
            enc([text_of[k] for k in unique_keys], normalize), dtype=np.float32
        )
        return vecs[[pos[k] for k in keys]]

    cached = dict(zip(unique_keys, cache.get_many(unique_keys)))
    missing = [k for k in unique_keys if cached[k] is None]
    if missing:
        fresh = np.asarray(
            enc([text_of[k] for k in missing], normalize), dtype=np.float32
        )
        cache.put_many(missing, fresh)
        for k, v in zip(missing, fresh):
            cached[k] = v
    out = np.empty((n, settings.EMBED_DIM), dtype=np.float32)
    for i, k in enumerate(keys):
        out[i] = cached[k]
    return out


def encode_one(text: str, normalize: bool = True) -> List[float]:
    """Encode a single string to a python list (for JSON / SQL params)."""
    vec = encode([text], normalize=normalize)
    if vec.size == 0:
        return [0.0] * settings.EMBED_DIM
    return vec[0].tolist()
