"""ATHENA_REGISTRATION_ALLOWLIST limits who can create an account."""
from __future__ import annotations

import pytest
from fastapi import HTTPException

from app.api import auth
from app.core.config import get_settings
from app.schemas.auth import UserCreate


class _Stop(Exception):
    """Raised by the fake session: the allowlist let the request through."""


class _FakeSession:
    async def execute(self, *args, **kwargs):
        raise _Stop


@pytest.fixture
def allowlist(monkeypatch):
    def _set(values):
        monkeypatch.setattr(get_settings(), "registration_allowlist", values)

    return _set


async def test_open_when_allowlist_empty(allowlist):
    allowlist([])
    with pytest.raises(_Stop):
        await auth.register(
            UserCreate(email="anyone@example.com", password="Sup3rStrong!pass"),
            _FakeSession(),
        )


async def test_listed_address_may_register(allowlist):
    allowlist(["Owner@Example.com"])
    with pytest.raises(_Stop):
        await auth.register(
            UserCreate(email="owner@example.com", password="Sup3rStrong!pass"),
            _FakeSession(),
        )


async def test_other_addresses_get_the_generic_refusal(allowlist):
    allowlist(["owner@example.com"])
    with pytest.raises(HTTPException) as exc:
        await auth.register(
            UserCreate(email="stranger@example.com", password="Sup3rStrong!pass"),
            _FakeSession(),
        )
    assert exc.value.status_code == 400
    assert exc.value.detail == "Unable to register with those credentials."
