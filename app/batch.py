"""Batch-level approval and execution for multiple validated imports.

A batch shares one requested output status across 1..20 validated imports.
Every member is preflighted against its frozen fingerprint (and manifest) before
execution, and all members commit inside a single transaction so publication is
all-or-nothing. Per-import provenance is preserved because the shared commit
helpers write a FeatureProvenance row per committed row. See the single-import
flow in ``app.imports`` for the snapshot, fingerprint and commit helpers.
"""

import os
import uuid
from datetime import UTC, datetime, timedelta

from fastapi import HTTPException
from sqlalchemy import and_, or_, select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session, selectinload

from app.imports import (
    _active_approval,
    _active_batch,
    _committed_rows,
    _expire_active_approval,
    _expire_active_batch,
    _fingerprint,
    _require_commit_ready,
    _snapshot,
    _write_import_features,
    manifest_fingerprint,
)
from app.models import (
    ImportApprovalBatch,
    ImportApprovalBatchItem,
    ImportJob,
)
from app.pagination import clamp_limit, decode_cursor, encode_cursor
from app.schemas import (
    BatchApprovalDecision,
    BatchRequest,
    ImportApprovalBatchItemRead,
    ImportApprovalBatchRead,
    ImportCommit,
)

MAX_BATCH_IMPORTS = 20
MAX_BATCH_ROWS = 10_000


def _sorted_import_ids(import_ids: list[uuid.UUID]) -> list[uuid.UUID]:
    if len(set(import_ids)) != len(import_ids):
        raise HTTPException(
            status_code=422, detail="Duplicate import IDs are not allowed"
        )
    return sorted(import_ids)


def _loaded_job(
    session: Session, import_id: uuid.UUID, *, lock: bool = False
) -> ImportJob:
    statement = (
        select(ImportJob)
        .where(ImportJob.id == import_id)
        .options(selectinload(ImportJob.rows), selectinload(ImportJob.layer))
    )
    if lock:
        statement = statement.with_for_update()
    job = session.scalar(statement)
    if job is None:
        raise HTTPException(status_code=404, detail="Import not found")
    return job


def _require_ready_jobs(
    session: Session, import_ids: list[uuid.UUID]
) -> list[ImportJob]:
    """Lock members in deterministic order and validate membership.

    Returns the locked member imports in deterministic UUID order.
    """
    jobs: list[ImportJob] = []
    for import_id in import_ids:
        job = _loaded_job(session, import_id, lock=True)
        if job.status != "validated":
            raise HTTPException(status_code=409, detail="Import is no longer pending")
        if job.invalid_count:
            raise HTTPException(
                status_code=409, detail="Resolve invalid rows before committing"
            )
        if any(
            row.candidate_feature_ids and row.resolution is None for row in job.rows
        ):
            raise HTTPException(
                status_code=409,
                detail="Resolve duplicate candidates before committing",
            )
        if job.manifest_fingerprint is not None and (
            manifest_fingerprint(job) != job.manifest_fingerprint
        ):
            raise HTTPException(
                status_code=409,
                detail="Import manifest has changed since validation",
            )
        _expire_active_approval(session, import_id)
        if _active_approval(session, import_id, lock=True) is not None:
            raise HTTPException(
                status_code=409, detail="Import already has an active approval"
            )
        _expire_active_batch(session, import_id)
        if _active_batch(session, import_id, lock=True) is not None:
            raise HTTPException(
                status_code=409,
                detail="Import is already in another active batch",
            )
        jobs.append(job)
    return jobs


def create_batch_request(
    session: Session, payload: BatchRequest, requester: str
) -> ImportApprovalBatchRead:
    import_ids = _sorted_import_ids(payload.import_ids)
    if len(import_ids) > MAX_BATCH_IMPORTS:
        raise HTTPException(
            status_code=422,
            detail=f"A batch may hold at most {MAX_BATCH_IMPORTS} imports",
        )
    jobs = _require_ready_jobs(session, import_ids)
    total_rows = sum(job.row_count for job in jobs)
    if total_rows > MAX_BATCH_ROWS:
        raise HTTPException(
            status_code=422,
            detail=f"A batch may hold at most {MAX_BATCH_ROWS} rows",
        )
    status = payload.status
    now = datetime.now(UTC)
    batch = ImportApprovalBatch(
        requested_status=status,
        requester=requester,
        expires_at=now + timedelta(minutes=_batch_ttl_minutes()),
    )
    for job in jobs:
        snapshot = _snapshot(job, status)
        resolved = sum(
            bool(row.candidate_feature_ids and row.resolution) for row in job.rows
        )
        summary = {
            "layer_id": str(job.layer_id),
            "layer_slug": job.layer.slug,
            "layer_name": job.layer.name,
            "filename": job.filename,
            "format": job.format,
            "row_count": job.row_count,
            "valid_count": max(job.row_count - job.invalid_count, 0),
            "invalid_count": job.invalid_count,
            "candidate_count": job.candidate_count,
            "resolved_candidate_count": resolved,
            "unresolved_candidate_count": job.candidate_count - resolved,
        }
        batch.items.append(
            ImportApprovalBatchItem(
                import_id=job.id,
                fingerprint=_fingerprint(snapshot),
                manifest_fingerprint=manifest_fingerprint(job),
                summary=summary,
            )
        )
    batch.fingerprint = _batch_fingerprint(batch.requested_status, batch.items)
    session.add(batch)
    session.commit()
    session.refresh(batch)
    return _batch_read(batch)


def decide_batch(
    session: Session,
    batch_id: uuid.UUID,
    payload: BatchApprovalDecision,
    approver: str,
) -> ImportApprovalBatchRead:
    initial_batch = _loaded_batch(session, batch_id)
    member_ids = sorted(item.import_id for item in initial_batch.items)
    jobs = {
        import_id: _loaded_job(session, import_id, lock=True)
        for import_id in member_ids
    }
    batch = _loaded_batch(session, batch_id, lock=True)
    if batch.state != "pending":
        raise HTTPException(status_code=409, detail="Batch has already been decided")
    if batch.expires_at <= datetime.now(UTC):
        batch.state = "expired"
        session.commit()
        raise HTTPException(status_code=409, detail="Batch has expired")
    if payload.decision == "approve":
        current_ids = sorted(item.import_id for item in batch.items)
        if (
            member_ids != current_ids
            or _batch_fingerprint(batch.requested_status, batch.items)
            != batch.fingerprint
            or _preflight_members(session, batch, batch.requested_status, jobs) is None
        ):
            batch.state = "stale"
            session.commit()
            raise HTTPException(status_code=409, detail="A batch member is stale")
    batch.approver = approver
    batch.approved_at = datetime.now(UTC)
    if payload.decision == "approve":
        batch.state = "approved"
    else:
        batch.state = "rejected"
        batch.rejection_reason = payload.reason
    session.commit()
    session.refresh(batch)
    return _batch_read(batch)


def execute_batch(
    session: Session,
    batch_id: uuid.UUID,
    executor: str,
) -> list[ImportJob]:
    """Preflight every member, then commit all members in one transaction."""
    # Lock import rows first, in UUID order, because import mutations use the
    # same job -> batch lock order when marking approvals stale.
    initial_batch = _loaded_batch(session, batch_id)
    member_ids = sorted(item.import_id for item in initial_batch.items)
    jobs = {
        import_id: _loaded_job(session, import_id, lock=True)
        for import_id in member_ids
    }
    batch = _loaded_batch(session, batch_id, lock=True)
    if batch.state != "approved":
        raise HTTPException(status_code=409, detail="Batch is not approved")
    if batch.expires_at <= datetime.now(UTC):
        batch.state = "expired"
        session.commit()
        raise HTTPException(status_code=409, detail="Batch has expired")
    status = batch.requested_status
    if member_ids != sorted(item.import_id for item in batch.items):
        batch.state = "stale"
        session.commit()
        raise HTTPException(status_code=409, detail="Batch membership has changed")
    if _batch_fingerprint(status, batch.items) != batch.fingerprint:
        batch.state = "stale"
        session.commit()
        raise HTTPException(status_code=409, detail="Batch manifest has changed")
    members = _preflight_members(session, batch, status, jobs)
    if members is None:
        batch.state = "stale"
        session.commit()
        raise HTTPException(status_code=409, detail="A batch member is stale")
    try:
        with session.begin_nested():
            for job in members:
                _write_import_features(
                    session,
                    job,
                    ImportCommit(status=status),
                    _committed_rows(job),
                )
            batch.state = "executed"
            batch.executor = executor
            batch.executed_at = datetime.now(UTC)
            session.flush()
        session.commit()
    except SQLAlchemyError:
        session.rollback()
        try:
            failed_batch = _loaded_batch(session, batch_id, lock=True)
            if failed_batch.state == "executed":
                return [_loaded_job(session, import_id) for import_id in member_ids]
            if failed_batch.state == "approved":
                failed_batch.state = "failed"
                failed_batch.failure_reason = "Authoritative import commit failed"
                session.commit()
        except SQLAlchemyError:
            session.rollback()
        raise HTTPException(status_code=409, detail="Publication failed") from None
    return members


def _preflight_members(
    session: Session,
    batch: ImportApprovalBatch,
    status: str,
    jobs: dict[uuid.UUID, ImportJob],
) -> list[ImportJob] | None:
    """Return members ready to commit, or None if any member is stale."""
    members: list[ImportJob] = []
    for item in sorted(batch.items, key=lambda item: item.import_id):
        job = jobs.get(item.import_id)
        if job is None:
            return None
        if job.status != "validated":
            return None
        if _fingerprint(_snapshot(job, status)) != item.fingerprint:
            return None
        current_manifest = manifest_fingerprint(job)
        if job.manifest_fingerprint is not None and (
            current_manifest != job.manifest_fingerprint
        ):
            return None
        if current_manifest != item.manifest_fingerprint:
            return None
        try:
            _require_commit_ready(session, job)
        except HTTPException:
            return None
        members.append(job)
    return members


def _loaded_batch(
    session: Session, batch_id: uuid.UUID, *, lock: bool = False
) -> ImportApprovalBatch:
    statement = (
        select(ImportApprovalBatch)
        .where(ImportApprovalBatch.id == batch_id)
        .options(selectinload(ImportApprovalBatch.items))
        .execution_options(populate_existing=True)
    )
    if lock:
        statement = statement.with_for_update()
    batch = session.scalar(statement)
    if batch is None:
        raise HTTPException(status_code=404, detail="Batch not found")
    return batch


def _batch_fingerprint(
    requested_status: str, items: list[ImportApprovalBatchItem]
) -> str:
    manifest = {
        "requested_status": requested_status,
        "items": [
            {
                "import_id": str(item.import_id),
                "fingerprint": item.fingerprint,
                "manifest_fingerprint": item.manifest_fingerprint,
                "summary": item.summary,
            }
            for item in sorted(items, key=lambda item: item.import_id)
        ],
    }
    return _fingerprint(manifest)


def _batch_ttl_minutes() -> int:
    try:
        return max(1, int(os.getenv("BATCH_APPROVAL_TTL_MINUTES", "60")))
    except ValueError as error:
        raise RuntimeError("BATCH_APPROVAL_TTL_MINUTES must be an integer") from error


def _batch_read(batch: ImportApprovalBatch) -> ImportApprovalBatchRead:
    return ImportApprovalBatchRead(
        id=str(batch.id),
        fingerprint=batch.fingerprint,
        requested_status=batch.requested_status,
        requester=batch.requester,
        requested_at=batch.requested_at,
        state=batch.state,
        approver=batch.approver,
        approved_at=batch.approved_at,
        rejection_reason=batch.rejection_reason,
        expires_at=batch.expires_at,
        executor=batch.executor,
        executed_at=batch.executed_at,
        failure_reason=batch.failure_reason,
        items=[
            ImportApprovalBatchItemRead(
                import_id=str(item.import_id),
                fingerprint=item.fingerprint,
                manifest_fingerprint=item.manifest_fingerprint,
                **item.summary,
            )
            for item in sorted(batch.items, key=lambda item: item.import_id)
        ],
    )


def _uuid(value: object) -> uuid.UUID:
    try:
        return uuid.UUID(str(value))
    except (TypeError, ValueError) as error:
        raise HTTPException(status_code=422, detail="Invalid cursor") from error


def _datetime(value: object) -> datetime:
    try:
        return datetime.fromisoformat(str(value))
    except (TypeError, ValueError) as error:
        raise HTTPException(status_code=422, detail="Invalid cursor") from error


def list_batches(
    session: Session,
    state: str | None,
    limit: int,
    cursor: str | None,
) -> tuple[list[ImportApprovalBatchRead], str | None]:
    limit = clamp_limit(limit)
    after = decode_cursor(cursor, {"requested_at", "id"}) if cursor else None
    statement = select(ImportApprovalBatch)
    if state == "active":
        statement = statement.where(
            ImportApprovalBatch.state.in_(("pending", "approved"))
        )
    elif state:
        statement = statement.where(ImportApprovalBatch.state == state)
    if after is not None:
        requested_at = _datetime(after["requested_at"])
        batch_id = _uuid(after["id"])
        statement = statement.where(
            or_(
                ImportApprovalBatch.requested_at < requested_at,
                and_(
                    ImportApprovalBatch.requested_at == requested_at,
                    ImportApprovalBatch.id < batch_id,
                ),
            )
        )
    statement = (
        statement.order_by(
            ImportApprovalBatch.requested_at.desc(), ImportApprovalBatch.id.desc()
        )
        .options(selectinload(ImportApprovalBatch.items))
        .limit(limit + 1)
    )
    rows = list(session.scalars(statement))
    next_cursor = None
    if len(rows) > limit:
        rows = rows[:limit]
        last = rows[-1]
        next_cursor = encode_cursor(
            {"requested_at": last.requested_at.isoformat(), "id": str(last.id)}
        )
    _expire_due(session, [batch for batch in rows])
    return [_batch_read(batch) for batch in rows], next_cursor


def get_batch(session: Session, batch_id: uuid.UUID) -> ImportApprovalBatchRead:
    batch = _loaded_batch(session, batch_id)
    _expire_due(session, [batch])
    return _batch_read(batch)


def _expire_due(session: Session, batches: list[ImportApprovalBatch]) -> None:
    now = datetime.now(UTC)
    changed = False
    for batch in batches:
        if batch.state in ("pending", "approved") and batch.expires_at <= now:
            batch.state = "expired"
            changed = True
    if changed:
        session.commit()
