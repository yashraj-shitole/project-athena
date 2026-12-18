"""The optional ONNX Runtime embedding backend.

``OnnxEncoder`` must give the same vectors as sentence-transformers for a
Transformer -> mean pooling model, and ``get_model`` must fall back to
torch when the ONNX files are not there. The parity test builds a tiny
random BERT on the fly (no download), so it runs offline; it is skipped
where the ONNX exporter's dependencies are missing.
"""
from __future__ import annotations

import numpy as np
import pytest

from app.core.config import settings
from app.services import embedding

_WORDS = (
    "the a athena parses documents fast text chunk vector search page "
    "table row report quarterly revenue latency model query answer"
).split()


def _build_tiny_model(root):
    torch = pytest.importorskip("torch")
    pytest.importorskip("onnx")
    from sentence_transformers import SentenceTransformer, models
    from tokenizers import Tokenizer, models as tmodels, normalizers, pre_tokenizers
    from tokenizers.processors import TemplateProcessing
    from transformers import BertConfig, BertModel, BertTokenizerFast

    vocab = ["[PAD]", "[UNK]", "[CLS]", "[SEP]", "[MASK]"] + _WORDS
    tok = Tokenizer(
        tmodels.WordPiece({w: i for i, w in enumerate(vocab)}, unk_token="[UNK]")
    )
    tok.normalizer = normalizers.BertNormalizer(lowercase=True)
    tok.pre_tokenizer = pre_tokenizers.BertPreTokenizer()
    tok.post_processor = TemplateProcessing(
        single="[CLS] $A [SEP]",
        special_tokens=[("[CLS]", 2), ("[SEP]", 3)],
    )
    hf_dir = root / "hf"
    BertTokenizerFast(tokenizer_object=tok).save_pretrained(hf_dir)
    torch.manual_seed(0)
    BertModel(
        BertConfig(
            vocab_size=len(vocab),
            hidden_size=32,
            num_hidden_layers=2,
            num_attention_heads=2,
            intermediate_size=64,
            max_position_embeddings=64,
        )
    ).save_pretrained(hf_dir)

    st_dir = root / "st"
    st = SentenceTransformer(
        modules=[
            models.Transformer(str(hf_dir), max_seq_length=32),
            models.Pooling(32, "mean"),
        ],
        device="cpu",
    )
    st.save(str(st_dir))

    class Wrap(torch.nn.Module):
        def __init__(self, bert):
            super().__init__()
            self.bert = bert

        def forward(self, input_ids, attention_mask, token_type_ids):
            return self.bert(
                input_ids=input_ids,
                attention_mask=attention_mask,
                token_type_ids=token_type_ids,
            ).last_hidden_state

    bert = st[0].auto_model.eval()
    (st_dir / "onnx").mkdir()
    ex = torch.ones((1, 4), dtype=torch.long)
    try:
        torch.onnx.export(
            Wrap(bert),
            (ex, ex, torch.zeros_like(ex)),
            str(st_dir / "onnx" / "model.onnx"),
            input_names=["input_ids", "attention_mask", "token_type_ids"],
            output_names=["last_hidden_state"],
            dynamic_axes={
                n: {0: "batch", 1: "seq"}
                for n in ("input_ids", "attention_mask", "token_type_ids", "last_hidden_state")
            },
            opset_version=17,
            dynamo=False,
        )
    except Exception as exc:  # noqa: BLE001
        pytest.skip(f"ONNX export unavailable here: {exc}")
    return st, st_dir


def test_onnx_matches_sentence_transformers(tmp_path):
    pytest.importorskip("onnxruntime")
    st, st_dir = _build_tiny_model(tmp_path)
    texts = [
        "Athena parses documents fast.",
        "the quarterly revenue report",
        "a",
        "search " * 40,  # longer than max_seq_length: truncated the same way
        "unknownword table row",
    ]
    want = st.encode(texts, normalize_embeddings=True, convert_to_numpy=True)
    enc = embedding.OnnxEncoder(str(st_dir), "onnx/model.onnx")
    got = enc.encode(texts, batch_size=2, normalize_embeddings=True)
    assert got.shape == want.shape
    assert np.max(np.abs(got - want)) < 1e-4
    assert enc.encode([]).shape[0] == 0


def test_onnx_backend_falls_back_to_torch(monkeypatch, tmp_path):
    loaded = {}

    class FakeST:
        def __init__(self, name):
            loaded["name"] = name

    import sentence_transformers

    monkeypatch.setattr(sentence_transformers, "SentenceTransformer", FakeST)
    monkeypatch.setattr(settings, "embedding_backend", "onnx", raising=False)
    monkeypatch.setattr(
        settings, "embedding_model_name", str(tmp_path / "no-such-model"), raising=False
    )
    monkeypatch.setattr(embedding, "_model", None)
    try:
        model = embedding.get_model()
        assert isinstance(model, FakeST)
        assert loaded["name"] == str(tmp_path / "no-such-model")
    finally:
        embedding._model = None


@pytest.mark.parametrize("setting, expected", [(2, 2), (0, None)])
def test_onnx_thread_setting(monkeypatch, tmp_path, setting, expected):
    """``embedding_threads`` pins ONNX Runtime's intra-op threads; 0 keeps
    the automatic cpu_count split."""
    ort = pytest.importorskip("onnxruntime")
    from tokenizers import Tokenizer, models as tmodels

    vocab = {"[PAD]": 0, "[UNK]": 1}
    Tokenizer(tmodels.WordPiece(vocab, unk_token="[UNK]")).save(
        str(tmp_path / "tokenizer.json")
    )
    (tmp_path / "onnx").mkdir()
    (tmp_path / "onnx" / "model.onnx").write_bytes(b"")

    seen = {}

    class FakeSession:
        def __init__(self, path, sess_options=None, providers=None):
            seen["threads"] = sess_options.intra_op_num_threads

        def get_inputs(self):
            return []

    monkeypatch.setattr(ort, "InferenceSession", FakeSession)
    monkeypatch.setattr(settings, "embedding_threads", setting, raising=False)
    monkeypatch.setattr(settings, "ingest_embed_workers", 1, raising=False)
    embedding.OnnxEncoder(str(tmp_path), "onnx/model.onnx")
    import os

    want = expected if expected is not None else max(1, os.cpu_count() or 4)
    assert seen["threads"] == want
