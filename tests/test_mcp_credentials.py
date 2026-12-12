import hashlib
import uuid
from datetime import datetime

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.database import get_session
from app.main import app
from app.models import McpCredential

CREATE_URL = "/api/v1/admin/mcp-credentials"
REVOKE_URL = "/api/v1/admin/mcp-credentials/{id}/revoke"
VERIFY_URL = "/api/v1/mcp-auth/verify"

METADATA_FIELDS = {
    "id",
    "client_id",
    "name",
    "mode",
    "created_at",
    "created_by",
    "revoked_at",
    "revoked_by",
}

EMPTY_FIELDS = {"active": False, "client_id": None, "mode": None, "scopes": []}


def clear_tokens(monkeypatch) -> None:
    for name in (
        "GEO_READ_TOKEN",
        "GEO_STAGE_TOKEN",
        "GEO_ADMIN_TOKEN",
    ):
        monkeypatch.delenv(name, raising=False)


def set_tokens(monkeypatch) -> None:
    clear_tokens(monkeypatch)
    monkeypatch.setenv("GEO_READ_TOKEN", "read-token")
    monkeypatch.setenv("GEO_STAGE_TOKEN", "stage-token")
    monkeypatch.setenv("GEO_ADMIN_TOKEN", "admin-token")


def headers(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def create(client, name: str, mode: str, token: str = "admin-token") -> dict:
    payload = {"name": name, "mode": mode}
    route = CREATE_URL
    return client.post(route, headers=headers(token), json=payload)


def revoke(client, credential_id: str, token: str = "admin-token") -> dict:
    return client.post(REVOKE_URL.format(id=credential_id), headers=headers(token))


def verify(client, token_hash: str, token: str = "read-token") -> dict:
    return client.post(
        VERIFY_URL, headers=headers(token), json={"token_hash": token_hash}
    )


@pytest.fixture(autouse=True)
def session(monkeypatch):
    # A deterministic in-memory session stands in for PostGIS so the whole
    # credential lifecycle runs without a live database.
    set_tokens(monkeypatch)
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    McpCredential.__table__.create(engine)
    fake = sessionmaker(bind=engine, expire_on_commit=False)()
    monkeypatch.setitem(app.dependency_overrides, get_session, lambda: fake)
    yield fake
    fake.close()


@pytest.fixture
def client() -> TestClient:
    return TestClient(app)


def stored_credentials(session) -> list:
    return list(session.scalars(select(McpCredential)))


def test_create_requires_admin_and_returns_token_once(client, session) -> None:
    assert create(client, "a", "read", token="").status_code == 401
    assert create(client, "a", "read", token="read-token").status_code == 403
    assert create(client, "a", "read", token="stage-token").status_code == 403

    response = create(client, "edge monitor", "read")
    assert response.status_code == 201
    body = response.json()
    assert set(body) == METADATA_FIELDS | {"token"}
    token = body["token"]
    assert token.startswith("mcp_")
    # Cache-Control prevents any persistence of the one-time secret.
    assert response.headers["cache-control"] == "no-store"

    rows = stored_credentials(session)
    assert len(rows) == 1
    row = rows[0]
    assert row.token_hash == hashlib.sha256(token.encode()).hexdigest()
    # The public client_id is distinct from the secret token.
    assert row.client_id != token
    assert body["client_id"] != token
    # The plaintext token never reaches persistent storage.
    assert token not in str(
        [row.token_hash, row.client_id, row.name, row.mode, row.created_by]
    )


def test_list_redacts_secret_and_reports_only_metadata(client) -> None:
    first = create(client, "one", "read").json()
    create(client, "two", "staging")

    listing = client.get(CREATE_URL, headers=headers("admin-token"))
    assert listing.status_code == 200
    items = listing.json()["items"]
    assert len(items) == 2
    for item in items:
        assert set(item) == METADATA_FIELDS
        assert "token" not in item
        assert "token_hash" not in item
        assert first["token"] not in listing.text


def test_list_requires_admin(client) -> None:
    response = client.get(CREATE_URL, headers=headers("read-token"))
    assert response.status_code == 403


def test_metadata_fields_populate_created_by_and_null_revocation(client) -> None:
    body = create(client, "svc", "staging").json()
    assert body["created_by"] == "geo-admin"
    assert datetime.fromisoformat(body["created_at"]).tzinfo is not None
    assert body["revoked_at"] is None
    assert body["revoked_by"] is None


def test_validation_rejects_empty_long_or_invalid_name(client) -> None:
    assert create(client, "   ", "read").status_code == 422
    assert create(client, "x" * 101, "read").status_code == 422
    assert create(client, "x", "publish").status_code == 422


def test_verify_maps_mode_to_scopes_and_rejects_unknown(client) -> None:
    read = create(client, "reader", "read").json()
    staging = create(client, "stager", "staging").json()
    read_hash = hashlib.sha256(read["token"].encode()).hexdigest()
    staging_hash = hashlib.sha256(staging["token"].encode()).hexdigest()

    # An unauthenticated verify request is rejected before lookup.
    assert verify(client, "a" * 64, token="").status_code == 401
    # A well-formed hash for a missing credential is simply inactive.
    assert verify(client, "a" * 64).json() == EMPTY_FIELDS
    read_verify = verify(client, read_hash).json()
    staging_verify = verify(client, staging_hash).json()
    assert read_verify == {
        "active": True,
        "client_id": read["client_id"],
        "mode": "read",
        "scopes": ["read"],
    }
    assert staging_verify == {
        "active": True,
        "client_id": staging["client_id"],
        "mode": "staging",
        "scopes": ["stage"],
    }
    # The hash is never echoed back.
    assert "token_hash" not in read_verify


def test_verify_rejects_plaintext_and_malformed_hash(client) -> None:
    credential = create(client, "svc", "read").json()
    # The plaintext token is not a 64-hex digest and must never verify.
    assert verify(client, credential["token"]).status_code == 422
    assert verify(client, "ZZ" * 32).status_code == 422


def test_revoke_is_idempotent_and_hides_revoker_from_repeated_calls(client) -> None:
    credential = create(client, "temp", "read").json()

    first = revoke(client, credential["id"])
    assert first.status_code == 200
    revoked = first.json()
    assert revoked["revoked_at"] is not None
    assert revoked["revoked_by"] == "geo-admin"
    assert set(revoked) == METADATA_FIELDS

    first_revoked = datetime.fromisoformat(revoked["revoked_at"])
    assert first_revoked.tzinfo is not None

    # Idempotent: a second revoke keeps the same timezone-aware UTC timestamp.
    second = revoke(client, credential["id"])
    assert second.status_code == 200
    second_revoked = datetime.fromisoformat(second.json()["revoked_at"])
    assert second_revoked == first_revoked
    assert second.json()["revoked_by"] == "geo-admin"

    # A revoked credential no longer verifies.
    read_hash = hashlib.sha256(credential["token"].encode()).hexdigest()
    assert verify(client, read_hash).json() == EMPTY_FIELDS


def test_revoke_unknown_id_is_404(client) -> None:
    assert revoke(client, str(uuid.uuid4())).status_code == 404


def test_revoke_requires_admin(client) -> None:
    credential = create(client, "temp", "read").json()
    assert revoke(client, credential["id"], token="read-token").status_code == 403
    assert revoke(client, credential["id"], token="").status_code == 401
