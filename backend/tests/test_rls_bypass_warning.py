"""The startup check that warns when the DB role skips row-level security."""
from __future__ import annotations

from app.core import database


async def test_no_warning_on_sqlite():
    # The unit suite runs on SQLite, which has no roles or RLS.
    assert database.engine.dialect.name == "sqlite"
    assert await database.rls_bypass_warning() is None
