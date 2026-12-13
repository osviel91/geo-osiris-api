import os

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import func, select, text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

import app.batch as batch_module
from app.database import engine
from app.main import app
from app.models import (
    Feature,
    FeatureProvenance,
    ImportApprovalBatch,
    ImportApprovalBatchItem,
    ImportJob,
)

pytestmark = pytest.mark.skipif(
    "TEST_DATABASE_URL" not in os.environ,
    reason="requires a PostGIS test database",
)

client = TestClient(app)
STAGE = {"Authorization": "Bearer stage"}
APPROVE = {"Authorization": "Bearer approve"}
PUBLISH = {"Authorization": "Bearer publish"}
READ = {"Authorization": "Bearer read"}
CREATE_URL = "/api/v1/admin/import-batches/approval-request"


@pytest.fixture(autouse=True)
def empty_database(monkeypatch):
    for name, value in {
        "GEO_READ_TOKEN": "read",
        "GEO_STAGE_TOKEN": "stage",
        "GEO_APPROVE_TOKEN": "approve",
        "GEO_PUBLISH_TOKEN": "publish",
        "GEO_ADMIN_TOKEN": "admin",
    }.items():
        monkeypatch.setenv(name, value)
    with engine.begin() as connection:
        connection.execute(
            text(
                "TRUNCATE import_approval_batches, import_approval_batch_items, "
                "import_approvals, import_rows, imports, external_sources, "
                "feature_provenance, features, layers CASCADE"
            )
        )


def create_layer(slug: str, **metadata) -> dict:
    response = client.post(
        "/api/v1/admin/layers",
        headers=STAGE,
        json={
            "slug": slug,
            "name": slug,
            "category": "TEST",
            "mode": "managed",
            "geometry_types": ["Point"],
            "metadata_": metadata,
        },
    )
    assert response.status_code == 200, response.text
    return response.json()


def stage(layer_id: str, content: str) -> dict:
    response = client.post(
        "/api/v1/admin/imports",
        headers=STAGE,
        json={
            "layer_id": layer_id,
            "filename": "batch.csv",
            "format": "csv",
            "content": content,
        },
    )
    assert response.status_code == 200, response.text
    return response.json()


def request_batch(import_ids: list[str], status: str = "published") -> dict:
    response = client.post(
        CREATE_URL,
        headers=STAGE,
        json={"import_ids": import_ids, "status": status},
    )
    assert response.status_code == 200, response.text
    return response.json()


def decide_batch(batch_id: str, decision: str = "approve") -> dict:
    response = client.post(
        f"/api/v1/admin/import-batches/{batch_id}/approval",
        headers=APPROVE,
        json={"decision": decision, "reason": "no" if decision == "reject" else None},
    )
    assert response.status_code == 200, response.text
    return response.json()


def commit_batch(batch_id: str):
    return client.post(
        f"/api/v1/admin/import-batches/{batch_id}/commit", headers=PUBLISH
    )


def test_batch_scopes_and_bounds() -> None:
    layer = create_layer("batch-scopes")
    a = stage(layer["id"], "longitude,latitude\n-3.7,40.4\n")
    b = stage(layer["id"], "longitude,latitude\n-3.8,40.5\n")

    assert (
        client.post(
            CREATE_URL,
            headers=APPROVE,
            json={"import_ids": [a["id"]], "status": "published"},
        ).status_code
        == 403
    )
    assert (
        client.post(
            CREATE_URL,
            headers=PUBLISH,
            json={"import_ids": [a["id"]], "status": "published"},
        ).status_code
        == 403
    )

    many = [
        stage(layer["id"], "longitude,latitude\n-3.7,40.4\n")["id"] for _ in range(21)
    ]
    assert (
        client.post(
            CREATE_URL, headers=STAGE, json={"import_ids": many, "status": "published"}
        ).status_code
        == 422
    )

    duplicate = client.post(
        CREATE_URL,
        headers=STAGE,
        json={"import_ids": [a["id"], a["id"], b["id"]], "status": "published"},
    )
    assert duplicate.status_code == 422


def test_batch_rejects_non_ready_members() -> None:
    layer = create_layer("batch-ready")
    a = stage(layer["id"], "longitude,latitude\n-3.7,40.4\n")
    missing = "00000000-0000-0000-0000-000000000000"
    assert (
        client.post(
            CREATE_URL,
            headers=STAGE,
            json={"import_ids": [a["id"], missing], "status": "published"},
        ).status_code
        == 404
    )

    invalid = stage(layer["id"], "longitude,latitude\nnot-a-number,40.4\n")
    assert (
        client.post(
            CREATE_URL,
            headers=STAGE,
            json={"import_ids": [invalid["id"]], "status": "published"},
        ).status_code
        == 409
    )

    dup_layer = create_layer(
        "batch-candidates", duplicate_detection={"identity_properties": ["callsign"]}
    )
    client.post(
        f"/api/v1/admin/layers/{dup_layer['id']}/features",
        headers=STAGE,
        json={
            "geometry": {"type": "Point", "coordinates": [-3.7, 40.4]},
            "properties": {"callsign": "DUP"},
        },
    )
    candidate = stage(dup_layer["id"], "longitude,latitude,callsign\n-3.7,40.4,DUP\n")
    assert (
        client.post(
            CREATE_URL,
            headers=STAGE,
            json={"import_ids": [candidate["id"]], "status": "published"},
        ).status_code
        == 409
    )

    active = stage(layer["id"], "longitude,latitude\n-3.9,40.6\n")
    request_batch([active["id"]])
    assert (
        client.post(
            CREATE_URL,
            headers=STAGE,
            json={"import_ids": [active["id"]], "status": "published"},
        ).status_code
        == 409
    )

    first = stage(layer["id"], "longitude,latitude\n-3.6,40.3\n")
    batch_one = request_batch([first["id"]])
    assert (
        client.post(
            CREATE_URL,
            headers=STAGE,
            json={"import_ids": [first["id"]], "status": "published"},
        ).status_code
        == 409
    )
    with Session(engine) as session:
        batch = session.scalar(
            select(ImportApprovalBatch).where(ImportApprovalBatch.id == batch_one["id"])
        )
        assert batch is not None and batch.state == "pending"


def test_batch_approval_and_commit() -> None:
    layer = create_layer("batch-commit")
    a = stage(layer["id"], "longitude,latitude\n-3.7,40.4\n-3.8,40.5\n")
    b = stage(layer["id"], "longitude,latitude\n-3.9,40.6\n")
    batch = request_batch([a["id"], b["id"]])
    assert batch["state"] == "pending"
    assert batch["requested_status"] == "published"
    assert batch["requester"] == "geo-stage"

    decided = decide_batch(batch["id"])
    assert decided["state"] == "approved"
    assert decided["approver"] == "geo-approve"

    response = commit_batch(batch["id"])
    assert response.status_code == 200, response.text
    committed = response.json()
    assert {item["id"] for item in committed} == {a["id"], b["id"]}
    assert all(item["status"] == "committed" for item in committed)

    with Session(engine) as session:
        batch_obj = session.scalar(
            select(ImportApprovalBatch).where(ImportApprovalBatch.id == batch["id"])
        )
        assert batch_obj is not None and batch_obj.state == "executed"
        assert batch_obj.executor == "geo-publish"
        assert session.scalar(select(func.count()).select_from(Feature)) == 3
        assert session.scalar(select(func.count()).select_from(FeatureProvenance)) == 3


def test_batch_rejection_blocks_execution() -> None:
    layer = create_layer("batch-reject")
    a = stage(layer["id"], "longitude,latitude\n-3.7,40.4\n")
    batch = request_batch([a["id"]])
    rejected = decide_batch(batch["id"], "reject")
    assert rejected["state"] == "rejected"
    assert rejected["rejection_reason"] == "no"
    assert commit_batch(batch["id"]).status_code == 409


def test_batch_stale_member_blocks_execution() -> None:
    layer = create_layer("batch-stale")
    a = stage(layer["id"], "longitude,latitude\n-3.7,40.4\n")
    b = stage(layer["id"], "longitude,latitude\n-3.8,40.5\n")
    batch = request_batch([a["id"], b["id"]])
    decide_batch(batch["id"])

    with Session(engine) as session:
        item = session.scalar(
            select(ImportApprovalBatchItem).where(
                ImportApprovalBatchItem.import_id == a["id"]
            )
        )
        item.fingerprint = "0" * 64
        session.commit()

    assert commit_batch(batch["id"]).status_code == 409
    with Session(engine) as session:
        batch_obj = session.scalar(
            select(ImportApprovalBatch).where(ImportApprovalBatch.id == batch["id"])
        )
        assert batch_obj is not None and batch_obj.state == "stale"
        assert session.scalar(select(func.count()).select_from(Feature)) == 0


def test_batch_manifest_change_marks_stale() -> None:
    layer = create_layer("batch-manifest")
    a = stage(layer["id"], "longitude,latitude\n-3.7,40.4\n")
    batch = request_batch([a["id"]])
    decide_batch(batch["id"])

    with Session(engine) as session:
        job = session.scalar(select(ImportJob).where(ImportJob.id == a["id"]))
        assert job is not None
        job.filename = "changed-after-approval.csv"
        session.commit()

    assert commit_batch(batch["id"]).status_code == 409
    with Session(engine) as session:
        batch_obj = session.scalar(
            select(ImportApprovalBatch).where(ImportApprovalBatch.id == batch["id"])
        )
        assert batch_obj is not None and batch_obj.state == "stale"


def test_batch_all_or_nothing_commit(monkeypatch) -> None:
    layer = create_layer("batch-allornothing")
    a = stage(layer["id"], "longitude,latitude\n-3.7,40.4\n")
    b = stage(layer["id"], "longitude,latitude\n-3.8,40.5\n")
    batch = request_batch([a["id"], b["id"]])
    decide_batch(batch["id"])

    calls = {"n": 0}
    original = batch_module._write_import_features

    def flaky(session, job, payload, committed):
        calls["n"] += 1
        if calls["n"] == 2:
            raise SQLAlchemyError("boom")
        return original(session, job, payload, committed)

    monkeypatch.setattr(batch_module, "_write_import_features", flaky)
    assert commit_batch(batch["id"]).status_code == 409

    with Session(engine) as session:
        assert session.scalar(select(func.count()).select_from(Feature)) == 0
        jobs = {str(j.id): j.status for j in session.scalars(select(ImportJob))}
        assert jobs[a["id"]] == "validated"
        assert jobs[b["id"]] == "validated"
        batch_obj = session.scalar(
            select(ImportApprovalBatch).where(ImportApprovalBatch.id == batch["id"])
        )
        assert batch_obj is not None and batch_obj.state == "failed"
        assert batch_obj.failure_reason == "Authoritative import commit failed"


def test_batch_expiry_blocks_execution() -> None:
    from datetime import UTC, datetime, timedelta

    layer = create_layer("batch-expiry")
    a = stage(layer["id"], "longitude,latitude\n-3.7,40.4\n")
    batch = request_batch([a["id"]])
    decide_batch(batch["id"])

    with Session(engine) as session:
        batch_obj = session.scalar(
            select(ImportApprovalBatch).where(ImportApprovalBatch.id == batch["id"])
        )
        batch_obj.expires_at = datetime.now(UTC) - timedelta(seconds=1)
        session.commit()

    assert commit_batch(batch["id"]).status_code == 409
    with Session(engine) as session:
        batch_obj = session.scalar(
            select(ImportApprovalBatch).where(ImportApprovalBatch.id == batch["id"])
        )
        assert batch_obj is not None and batch_obj.state == "expired"


def test_batch_list_and_get() -> None:
    layer = create_layer("batch-read")
    a = stage(layer["id"], "longitude,latitude\n-3.7,40.4\n")
    b = stage(layer["id"], "longitude,latitude\n-3.8,40.5\n")
    batch = request_batch([a["id"], b["id"]])

    listing = client.get("/api/v1/admin/approval-batches", headers=READ)
    assert listing.status_code == 200, listing.text
    assert any(item["id"] == batch["id"] for item in listing.json()["items"])

    detail = client.get(f"/api/v1/admin/approval-batches/{batch['id']}", headers=READ)
    assert detail.status_code == 200, detail.text
    data = detail.json()
    assert data["state"] == "pending"
    ids = [item["import_id"] for item in data["items"]]
    assert set(ids) == {a["id"], b["id"]}
    assert ids == sorted(ids)


def test_batch_row_bound(monkeypatch) -> None:
    monkeypatch.setattr(batch_module, "MAX_BATCH_ROWS", 1)
    layer = create_layer("batch-rows")
    a = stage(layer["id"], "longitude,latitude\n-3.7,40.4\n")
    b = stage(layer["id"], "longitude,latitude\n-3.8,40.5\n")
    assert (
        client.post(
            CREATE_URL,
            headers=STAGE,
            json={"import_ids": [a["id"], b["id"]], "status": "published"},
        ).status_code
        == 422
    )


def test_single_import_flow_still_commits() -> None:
    layer = create_layer("single-preserved")
    a = stage(layer["id"], "longitude,latitude\n-3.7,40.4\n")
    assert (
        client.post(
            f"/api/v1/admin/imports/{a['id']}/approval-request",
            headers=STAGE,
            json={"status": "published"},
        ).status_code
        == 200
    )
    assert (
        client.post(
            f"/api/v1/admin/imports/{a['id']}/approval",
            headers=APPROVE,
            json={"decision": "approve"},
        ).status_code
        == 200
    )
    response = client.post(
        f"/api/v1/admin/imports/{a['id']}/commit", headers=PUBLISH, json={}
    )
    assert response.status_code == 200, response.text
    with Session(engine) as session:
        job = session.scalar(select(ImportJob).where(ImportJob.id == a["id"]))
        assert job is not None and job.status == "committed"
