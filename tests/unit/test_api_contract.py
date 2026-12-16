"""Contrato OpenAPI versionado y reglas de cursor independientes de la red."""

import json
from pathlib import Path

import pytest

from tournament_management.api.errors import ApiError
from tournament_management.app import create_app
from tournament_management.config import Settings
from tournament_management.events.sse import parse_cursor

ROOT = Path(__file__).resolve().parents[2]


def test_versioned_openapi_matches_application():
    contract = json.loads((ROOT / "contracts" / "openapi-v1.json").read_text())
    assert contract == create_app(Settings()).openapi()
    assert contract["info"]["version"] == "1.2.0"
    for name, path in contract["paths"].items():
        for operation in path.values() if name.startswith("/api/v1/") else ():
            assert "Retry-After" in operation["responses"]["503"]["headers"]
    overload = contract["paths"]["/api/v1/tournaments"]["post"]["responses"]["429"]
    assert "Retry-After" in overload["headers"]
    upload = contract["paths"]["/api/v1/competitors"]["post"]
    assert (
        upload["requestBody"]["content"]["application/octet-stream"]["schema"]["format"] == "binary"
    )


@pytest.mark.parametrize("cursor", ["other:1", "t1:-1", "t1:1.0", "t1:１２", "t1:1\n", "t1:1:1"])
def test_event_cursor_is_scoped_and_unambiguous(cursor):
    with pytest.raises(ApiError):
        parse_cursor("t1", cursor, 0)


def test_event_cursor_and_after_cannot_be_combined():
    assert parse_cursor("t1", "t1:10", 0) == 10
    assert parse_cursor("t1", None, 4) == 4
    with pytest.raises(ApiError):
        parse_cursor("t1", "t1:10", 4)


def test_internal_routes_never_reach_the_public_contract():
    # Las rutas de workers y de consenso (/internal/...) no son parte del contrato /api/v1.
    paths = create_app(Settings()).openapi()["paths"]
    assert paths and all(path.startswith(("/api/v1/", "/health", "/ready")) for path in paths)
    assert not [path for path in paths if "internal" in path]
