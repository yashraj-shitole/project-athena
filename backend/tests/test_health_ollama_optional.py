"""/health skips the built-in Ollama probe when ATHENA_OLLAMA_ENABLED=false."""
from __future__ import annotations

import httpx

from app.api import health as health_module


async def test_llm_probe_skipped_when_ollama_disabled(monkeypatch):
    monkeypatch.setattr(health_module._settings, "ollama_enabled", False)

    def _no_network(*args, **kwargs):  # pragma: no cover - fails the test if hit
        raise AssertionError("Ollama must not be probed when disabled")

    monkeypatch.setattr(httpx.AsyncClient, "get", _no_network)
    out = await health_module.health()
    assert out["checks"]["llm"] == {"ok": True, "ollama": "disabled"}


async def test_llm_probe_runs_by_default(monkeypatch):
    assert health_module._settings.ollama_enabled is True
    calls = []

    async def _fake_get(self, url, *args, **kwargs):
        calls.append(url)
        return httpx.Response(200, json={"models": []})

    monkeypatch.setattr(httpx.AsyncClient, "get", _fake_get)
    out = await health_module.health()
    assert calls and calls[0].endswith("/api/tags")
    assert out["checks"]["llm"]["ok"] is True
