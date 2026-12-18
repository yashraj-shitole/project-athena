"""Serve the built React app (frontend ``dist/``) from the API process.

Used where the API runs as a single web service with no nginx in front,
such as the free Render deployment (``Dockerfile.render``). Behind nginx
(docker-compose) this stays off: ``ATHENA_FRONTEND_DIST`` is unset.

It mirrors what ``infra/nginx-prod.conf`` does for the static app:

* ``/assets/*`` are content-hashed build files, served with a long
  immutable cache.
* Any other GET that no API route claims gets the file of that name from
  ``dist/`` if there is one (``favicon.ico`` and the like), else
  ``index.html`` so client-side routes (``/chat/...``) load the app.
* Paths under the API's own prefixes never fall back to ``index.html``;
  an unknown ``/api/...`` path stays a JSON 404.
* ``index.html`` carries nginx's CSP for the app, which allows inline
  ``style`` attributes (the UI animates with them). API responses keep
  the stricter policy from ``SecurityHeadersMiddleware``.
"""
from __future__ import annotations

from pathlib import Path

from fastapi import FastAPI, HTTPException
from fastapi.responses import FileResponse
from starlette.staticfiles import StaticFiles
from starlette.types import Scope

SPA_CSP = (
    "default-src 'self'; "
    "script-src 'self'; "
    "style-src 'self' 'unsafe-inline'; "
    "img-src 'self' data:; "
    "font-src 'self' data:; "
    "connect-src 'self'; "
    "object-src 'none'; "
    "base-uri 'self'; "
    "frame-ancestors 'none'; "
    "form-action 'self'"
)

# First path segments that belong to the API and must never be answered
# with the app's index.html.
_API_SEGMENTS = frozenset(
    {"api", "docs", "redoc", "openapi.json", "health", "model", "metrics"}
)


class _ImmutableStaticFiles(StaticFiles):
    async def get_response(self, path: str, scope: Scope):
        response = await super().get_response(path, scope)
        if response.status_code == 200:
            response.headers["Cache-Control"] = "public, max-age=31536000, immutable"
        return response


def mount_spa(app: FastAPI, dist: Path) -> None:
    """Register the static app on ``app``. Call after every API router."""
    root = Path(dist).resolve()
    index = root / "index.html"
    if not index.is_file():
        raise RuntimeError(
            f"ATHENA_FRONTEND_DIST={str(dist)!r} has no index.html; build the "
            "frontend (npm run build) or unset the setting."
        )

    assets = root / "assets"
    if assets.is_dir():
        app.mount("/assets", _ImmutableStaticFiles(directory=assets), name="spa-assets")

    def _index() -> FileResponse:
        return FileResponse(
            index,
            media_type="text/html",
            headers={"Cache-Control": "no-cache", "Content-Security-Policy": SPA_CSP},
        )

    @app.api_route("/", methods=["GET", "HEAD"], include_in_schema=False)
    async def spa_root() -> FileResponse:
        return _index()

    @app.api_route("/{full_path:path}", methods=["GET", "HEAD"], include_in_schema=False)
    async def spa_fallback(full_path: str) -> FileResponse:
        if full_path.split("/", 1)[0] in _API_SEGMENTS:
            raise HTTPException(status_code=404, detail="Not Found")
        if full_path:
            candidate = (root / full_path).resolve()
            if candidate.is_file() and candidate.is_relative_to(root):
                return FileResponse(candidate)
        return _index()
