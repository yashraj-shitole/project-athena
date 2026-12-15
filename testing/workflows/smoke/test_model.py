"""Smoke tests for the /model endpoint and the user-default connector
override. When the user has a default connector set, /model should
surface it instead of the env-var Ollama defaults.
"""
from __future__ import annotations

import pytest


pytestmark = pytest.mark.smoke


async def test_model_endpoint_exposes_built_in_when_no_default(unauth_client):
    r = await unauth_client.get("/model")
    assert r.status_code == 200
    data = r.json()
    # Without a user-default connector, the env-var Ollama config shows.
    assert data["provider"] == "ollama"


async def test_model_endpoint_connector_id_matches_provider(unauth_client):
    """Per docs/api.md, /model carries `connector_id` only when a
    user-default connector is registered. With the built-in Ollama
    config there is no connector, so the field is absent."""
    r = await unauth_client.get("/model")
    assert r.status_code == 200
    data = r.json()
    if data["provider"] == "ollama":
        assert data.get("connector_id") is None
    else:
        assert data.get("connector_id"), "a default connector should expose its id"
