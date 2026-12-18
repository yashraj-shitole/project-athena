"""Serving the built React app from the API (ATHENA_FRONTEND_DIST)."""
from __future__ import annotations

import pytest
from fastapi import APIRouter, FastAPI
from fastapi.testclient import TestClient

from app.core.security_headers import SecurityHeadersMiddleware
from app.core.spa import SPA_CSP, mount_spa


@pytest.fixture
def dist(tmp_path):
    d = tmp_path / "dist"
    (d / "assets").mkdir(parents=True)
    (d / "index.html").write_text("<!doctype html><div id=root></div>")
    (d / "assets" / "index-abc123.js").write_text("console.log(1)")
    (d / "favicon.svg").write_text("<svg/>")
    (tmp_path / "secret.txt").write_text("outside dist")
    return d


@pytest.fixture
def client(dist):
    from app.core import config as config_module

    config_module.get_settings.cache_clear()  # type: ignore[attr-defined]
    app = FastAPI()
    app.add_middleware(SecurityHeadersMiddleware)
    api = APIRouter()

    @api.get("/ping")
    async def ping():
        return {"pong": True}

    app.include_router(api, prefix="/api")

    @app.get("/health")
    async def health():
        return {"status": "ok"}

    mount_spa(app, dist)
    return TestClient(app)


def test_root_and_client_routes_get_index(client):
    for path in ("/", "/chat", "/chat/123", "/login"):
        r = client.get(path)
        assert r.status_code == 200, path
        assert "id=root" in r.text
        assert r.headers["Content-Security-Policy"] == SPA_CSP
        assert r.headers["Cache-Control"] == "no-cache"


def test_api_routes_still_win(client):
    assert client.get("/api/ping").json() == {"pong": True}
    assert client.get("/health").json() == {"status": "ok"}
    # API responses keep the middleware's policy, not the app's.
    assert client.get("/api/ping").headers["Content-Security-Policy"] != SPA_CSP


def test_unknown_api_paths_are_json_404(client):
    for path in ("/api/nope", "/docs/x", "/metrics/x"):
        r = client.get(path)
        assert r.status_code == 404, path
        assert r.headers["content-type"].startswith("application/json")


def test_assets_are_served_with_long_cache(client):
    r = client.get("/assets/index-abc123.js")
    assert r.status_code == 200
    assert "immutable" in r.headers["Cache-Control"]
    assert client.get("/assets/missing.js").status_code == 404


def test_top_level_files_and_no_escape_from_dist(client):
    assert client.get("/favicon.svg").text == "<svg/>"
    r = client.get("/..%2Fsecret.txt")
    assert "outside dist" not in r.text


def test_missing_index_fails_fast(tmp_path):
    with pytest.raises(RuntimeError):
        mount_spa(FastAPI(), tmp_path)


def test_empty_setting_means_off(monkeypatch):
    from app.core import config as config_module

    monkeypatch.setenv("ATHENA_FRONTEND_DIST", "")
    config_module.get_settings.cache_clear()  # type: ignore[attr-defined]
    try:
        assert config_module.get_settings().frontend_dist is None
    finally:
        config_module.get_settings.cache_clear()  # type: ignore[attr-defined]


def test_head_requests_work(client):
    r = client.head("/chat")
    assert r.status_code == 200
    assert r.headers["Content-Security-Policy"] == SPA_CSP
