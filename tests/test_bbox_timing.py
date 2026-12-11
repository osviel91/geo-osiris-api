import json
import logging
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import Mock
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

from app.database import get_session
from app.main import app

PATH = "/api/v1/layers/roads/features"
BBOX = "-12.34567,20,10,40"


@pytest.fixture
def session(monkeypatch, caplog):
    caplog.set_level(logging.INFO, logger="app.bbox_timing")
    session = Mock()
    session.scalar.return_value = SimpleNamespace(
        id=uuid4(), slug="roads", category="map"
    )
    session.execute.return_value.mappings.return_value = [
        {
            "id": uuid4(),
            "properties": {"name": "private-property" * 100},
            "geometry_json": '{"type":"Point","coordinates":[1.234567,30]}',
            "status": "published",
            "updated_at": datetime.now(UTC),
        }
        for _ in range(2)
    ]
    monkeypatch.setitem(app.dependency_overrides, get_session, lambda: session)
    return session


def events(caplog):
    return [r for r in caplog.records if r.name == "app.bbox_timing"]


@pytest.mark.parametrize("encoding", ["identity", "gzip"])
def test_bbox_timing(session, caplog, encoding):
    response = TestClient(app).get(
        PATH,
        params={"bbox": BBOX, "limit": 1, "precision": 6, "simplify": 0.01},
        headers={"Accept-Encoding": encoding, "Authorization": "Bearer private-token"},
    )
    assert response.status_code == 200
    assert len(response.json()["features"]) == 1
    (record,) = events(caplog)
    assert record.levelno == logging.INFO
    message = record.getMessage()
    for secret in (
        PATH,
        "-12.34567",
        "private-property",
        "1.234567",
        "private-token",
        response.json()["next_cursor"],
    ):
        assert secret not in message
    event = json.loads(message)
    assert (
        event.pop("app_ms")
        >= event.pop("db_fetch_ms") + event.pop("feature_assembly_ms")
        >= 0
    )
    assert event == {
        "event": "bbox_features_timing",
        "slug": "roads",
        "status": 200,
        "limit": 1,
        "precision": 6,
        "simplify": 0.01,
        "feature_count": 1,
        "response_bytes": int(response.headers["content-length"]),
        "content_encoding": response.headers.get("content-encoding"),
    }
    if encoding == "gzip":
        assert event["content_encoding"] == "gzip"
        assert event["response_bytes"] < len(response.content)
    else:
        assert event["content_encoding"] is None
        assert event["response_bytes"] == len(response.content)


def test_no_event_outside_bbox_features(session, caplog):
    client = TestClient(app)
    assert client.get(PATH).status_code == 200
    assert client.get("/health", params={"bbox": BBOX}).status_code == 200
    assert not events(caplog)


def test_invalid_cursor(session, caplog):
    response = TestClient(app).get(
        PATH, params={"bbox": BBOX, "cursor": "private-cursor"}
    )
    assert response.status_code == 422
    (record,) = events(caplog)
    assert "private-cursor" not in record.getMessage()
    assert json.loads(record.getMessage())["status"] == 422


def test_failure_propagates(session, caplog):
    session.execute.side_effect = RuntimeError("private-error")
    with pytest.raises(RuntimeError, match="private-error"):
        TestClient(app).get(PATH, params={"bbox": BBOX})
    (record,) = events(caplog)
    assert "private-error" not in record.getMessage()
    event = json.loads(record.getMessage())
    assert event["status"] == 500
    assert event["db_fetch_ms"] >= 0
    assert event["feature_assembly_ms"] is None


def test_assembly_failure_records_elapsed_stage(session, caplog):
    session.execute.return_value.mappings.return_value[0]["geometry_json"] = "invalid"
    with pytest.raises(json.JSONDecodeError):
        TestClient(app).get(PATH, params={"bbox": BBOX})
    (record,) = events(caplog)
    event = json.loads(record.getMessage())
    assert event["status"] == 500
    assert event["db_fetch_ms"] >= 0
    assert event["feature_assembly_ms"] >= 0
