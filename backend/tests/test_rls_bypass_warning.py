"""The startup check that warns when the DB role skips row-level security.

The suite runs on SQLite locally and on Postgres in CI, so these tests
swap in a fake engine instead of depending on the real database.
"""
from __future__ import annotations

from types import SimpleNamespace

import pytest

from app.core import database


class _Result:
    def __init__(self, row):
        self._row = row

    def first(self):
        return self._row


class _Conn:
    def __init__(self, row, error):
        self._row = row
        self._error = error

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def execute(self, _stmt):
        if self._error:
            raise RuntimeError("boom")
        return _Result(self._row)


def _fake_engine(dialect, row=None, error=False):
    return SimpleNamespace(
        dialect=SimpleNamespace(name=dialect),
        connect=lambda: _Conn(row, error),
    )


async def test_no_warning_on_sqlite(monkeypatch):
    monkeypatch.setattr(database, "engine", _fake_engine("sqlite"))
    assert await database.rls_bypass_warning() is None


@pytest.mark.parametrize(
    "row",
    [("athena_app", False, False), None],
)
async def test_no_warning_for_plain_role(monkeypatch, row):
    monkeypatch.setattr(database, "engine", _fake_engine("postgresql", row))
    assert await database.rls_bypass_warning() is None


@pytest.mark.parametrize(
    "row",
    [("neondb_owner", False, True), ("postgres", True, False)],
)
async def test_warns_when_role_bypasses_rls(monkeypatch, row):
    monkeypatch.setattr(database, "engine", _fake_engine("postgresql", row))
    warning = await database.rls_bypass_warning()
    assert warning is not None and row[0] in warning


async def test_check_failure_is_quiet(monkeypatch):
    monkeypatch.setattr(database, "engine", _fake_engine("postgresql", error=True))
    assert await database.rls_bypass_warning() is None
