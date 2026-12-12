"""MCP agent credential lifecycle for Geo Hub Admin and MCP auth verification.

Raw tokens are generated, returned to the admin once, and never persisted. Only
their SHA-256 digest is stored, so the database, list responses and logs never
contain a live secret.
"""

import hashlib
import secrets
import uuid
from datetime import UTC, datetime

import psycopg.errors
from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.models import McpCredential
from app.schemas import McpAuthVerifyResponse, McpCredentialCreate, McpCredentialRead

TOKEN_PREFIX = "mcp_"
TOKEN_BYTES = 32
CLIENT_ID_BYTES = 24
MAX_NAME_LENGTH = 100
MAX_HASH_LENGTH = 64

MODE_READ = "read"
MODE_STAGING = "staging"
SCOPES_BY_MODE = {MODE_READ: ["read"], MODE_STAGING: ["stage"]}


def _hash_token(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def _generate_token() -> str:
    # 32 bytes -> ~43 URL-safe characters of entropy; prefix is non-secret.
    return f"{TOKEN_PREFIX}{secrets.token_urlsafe(TOKEN_BYTES)}"


def _generate_client_id() -> str:
    # Public identifier returned in metadata; intentionally distinct from the
    # secret token so the geo.read list endpoint cannot leak a live credential.
    return secrets.token_urlsafe(CLIENT_ID_BYTES)


def _as_utc(value: datetime) -> datetime:
    """Normalize database datetimes to timezone-aware UTC for API responses."""
    if value.tzinfo is None:
        # SQLite drops timezone metadata; its timestamps are written in UTC here.
        return value.replace(tzinfo=UTC)
    return value.astimezone(UTC)


def _credential_read(credential: McpCredential) -> McpCredentialRead:
    return McpCredentialRead(
        id=str(credential.id),
        client_id=credential.client_id,
        name=credential.name,
        mode=credential.mode,
        created_at=_as_utc(credential.created_at),
        created_by=credential.created_by,
        revoked_at=(
            _as_utc(credential.revoked_at)
            if credential.revoked_at is not None
            else None
        ),
        revoked_by=credential.revoked_by,
    )


def list_credentials(session: Session) -> list[McpCredentialRead]:
    rows = session.scalars(
        select(McpCredential).order_by(McpCredential.created_at)
    ).all()
    return [_credential_read(credential) for credential in rows]


def _is_unique_violation(error: IntegrityError) -> bool:
    # SQLAlchemy wraps the driver error in IntegrityError.orig; inspect it to
    # distinguish a genuine unique conflict from other DB failures.
    original = getattr(error, "orig", None)
    return isinstance(original, psycopg.errors.UniqueViolation)


def create_credentials(
    session: Session, payload: McpCredentialCreate, actor: str
) -> tuple[McpCredentialRead, str]:
    name = payload.name.strip()
    if not name:
        raise HTTPException(status_code=422, detail="Name must not be empty")
    if len(name) > MAX_NAME_LENGTH:
        raise HTTPException(
            status_code=422, detail=f"Name must be at most {MAX_NAME_LENGTH} characters"
        )

    token = _generate_token()
    token_hash = _hash_token(token)
    if len(token_hash) != MAX_HASH_LENGTH:
        # Defensive: the digest length must match what verify() expects.
        raise RuntimeError("Token hash length is unexpected")

    credential = McpCredential(
        client_id=_generate_client_id(),
        token_hash=token_hash,
        name=name,
        mode=payload.mode,
        created_by=actor,
    )
    session.add(credential)
    try:
        session.commit()
        session.refresh(credential)
    except IntegrityError as error:
        session.rollback()
        if _is_unique_violation(error):
            raise HTTPException(
                status_code=409,
                detail="An MCP credential with this client already exists",
            ) from None
        raise
    except Exception:
        session.rollback()
        raise
    return _credential_read(credential), token


def revoke_credentials(
    session: Session, credential_id: uuid.UUID, actor: str
) -> McpCredentialRead:
    credential = session.get(McpCredential, credential_id)
    if credential is None:
        raise HTTPException(status_code=404, detail="MCP credential not found")
    if credential.revoked_at is None:
        credential.revoked_at = datetime.now(UTC)
        credential.revoked_by = actor
        session.commit()
    return _credential_read(credential)


def verify_token(session: Session, token_hash: str) -> McpAuthVerifyResponse:
    credential = session.scalar(
        select(McpCredential).where(McpCredential.token_hash == token_hash)
    )
    if credential is None or credential.revoked_at is not None:
        return McpAuthVerifyResponse(active=False)
    return McpAuthVerifyResponse(
        active=True,
        client_id=credential.client_id,
        mode=credential.mode,
        scopes=list(SCOPES_BY_MODE[credential.mode]),
    )
