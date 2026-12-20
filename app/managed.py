import json
import uuid
from datetime import UTC, datetime

from fastapi import HTTPException
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.freshness import touch_layer_data
from app.geometry import validate_geometry, validate_properties
from app.models import Feature, FeatureProvenance, Layer
from app.schemas import (
    BatchFeatureStatus,
    FeaturePatch,
    FeatureStatusBatchResult,
    FeatureWrite,
    LayerCreate,
    LayerUpdate,
)

_BATCH_FEATURE_STATUSES = ("draft", "published", "stale")


def create_layer(session: Session, payload: LayerCreate) -> Layer:
    layer = Layer(**payload.model_dump())
    session.add(layer)
    session.commit()
    session.refresh(layer)
    return layer


def update_layer(session: Session, layer_id: uuid.UUID, payload: LayerUpdate) -> Layer:
    layer = session.get(Layer, layer_id)
    if layer is None:
        raise HTTPException(status_code=404, detail="Layer not found")
    for field, value in payload.model_dump(exclude_unset=True).items():
        setattr(layer, field, value)
    session.commit()
    session.refresh(layer)
    return layer


def create_feature(
    session: Session, layer_id: uuid.UUID, payload: FeatureWrite
) -> Feature:
    layer = _managed_layer(session, layer_id)
    validate_geometry(payload.geometry, layer.geometry_types)
    validate_properties(payload.properties)
    feature = Feature(
        layer=layer,
        external_id=payload.external_id,
        geometry=func.ST_SetSRID(
            func.ST_GeomFromGeoJSON(json.dumps(payload.geometry)), 4326
        ),
        properties=payload.properties,
        status=payload.status,
        verified_at=payload.verified_at,
    )
    feature.provenance_records.append(
        FeatureProvenance(
            source_type=payload.source_type,
            source_name=payload.source_name,
            source_url=payload.source_url,
            source_record_id=payload.source_record_id,
            created_by="admin",
            metadata_={},
        )
    )
    session.add(feature)
    if payload.status == "published":
        touch_layer_data(session, layer.id)
    session.commit()
    session.refresh(feature)
    return feature


def patch_feature(
    session: Session, feature_id: uuid.UUID, payload: FeaturePatch
) -> Feature:
    feature = session.get(Feature, feature_id)
    if feature is None:
        raise HTTPException(status_code=404, detail="Feature not found")
    layer = _managed_layer(session, feature.layer_id)
    fields = payload.model_fields_set
    previous_status = feature.status
    changed: list[str] = []

    if "status" in fields and payload.status == "archived":
        raise HTTPException(
            status_code=409,
            detail="Use the feature archive lifecycle action",
        )
    if "status" in fields and previous_status == "archived":
        raise HTTPException(
            status_code=409,
            detail="Use the feature restore lifecycle action",
        )

    if "geometry" in fields and payload.geometry is not None:
        validate_geometry(payload.geometry, layer.geometry_types)
        feature.geometry = func.ST_SetSRID(
            func.ST_GeomFromGeoJSON(json.dumps(payload.geometry)), 4326
        )
        changed.append("geometry")

    if "properties" in fields and payload.properties is not None:
        merged = dict(feature.properties or {})
        for key, value in payload.properties.items():
            if value is None:
                merged.pop(key, None)
            else:
                merged[key] = value
        validate_properties(merged)
        if merged != (feature.properties or {}):
            feature.properties = merged
            changed.append("properties")

    if "external_id" in fields and payload.external_id != feature.external_id:
        feature.external_id = payload.external_id
        changed.append("external_id")

    if (
        "status" in fields
        and payload.status is not None
        and payload.status != feature.status
    ):
        feature.status = payload.status
        changed.append("status")

    if "verified_at" in fields and payload.verified_at != feature.verified_at:
        feature.verified_at = payload.verified_at
        changed.append("verified_at")

    if feature.status == "archived":
        if previous_status != "archived":
            feature.archived_at = datetime.now(UTC)
    else:
        feature.archived_at = None

    feature.provenance_records.append(
        FeatureProvenance(
            source_type=payload.source_type or "manual",
            source_name=payload.source_name,
            source_url=payload.source_url,
            source_record_id=payload.source_record_id,
            created_by="admin",
            metadata_={"action": "edit", "changed": changed, "actor": "admin"},
        )
    )
    if previous_status == "published" or feature.status == "published":
        touch_layer_data(session, feature.layer_id)
    session.commit()
    session.refresh(feature)
    return feature


def get_feature_status_counts(
    session: Session,
    layer_id: uuid.UUID,
    filter_status: BatchFeatureStatus | None = None,
) -> dict[str, int]:
    _managed_layer(session, layer_id)
    statement = (
        select(Feature.status, func.count())
        .where(
            Feature.layer_id == layer_id,
            Feature.archived_at.is_(None),
            Feature.status.in_(_BATCH_FEATURE_STATUSES),
        )
        .group_by(Feature.status)
    )
    if filter_status is not None:
        statement = statement.where(Feature.status == filter_status)

    counts = {status: 0 for status in _BATCH_FEATURE_STATUSES}
    for status, count in session.execute(statement):
        counts[status] = count
    return counts


def bulk_update_feature_statuses(
    session: Session,
    layer_id: uuid.UUID,
    target_status: BatchFeatureStatus,
    filter_status: BatchFeatureStatus | None,
    expected_count: int,
    actor: str,
) -> FeatureStatusBatchResult:
    _managed_layer(session, layer_id)
    statement = select(Feature).where(
        Feature.layer_id == layer_id,
        Feature.archived_at.is_(None),
        Feature.status.in_(_BATCH_FEATURE_STATUSES),
    )
    if filter_status is not None:
        statement = statement.where(Feature.status == filter_status)

    features = list(session.scalars(statement.order_by(Feature.id).with_for_update()))
    changed = [feature for feature in features if feature.status != target_status]
    if len(changed) != expected_count:
        raise HTTPException(
            status_code=409,
            detail="Feature status counts changed since preview; refresh and try again",
        )

    batch_id = uuid.uuid4() if changed else None
    changes_public_data = bool(changed) and (
        target_status == "published"
        or any(feature.status == "published" for feature in changed)
    )
    for feature in changed:
        previous_status = feature.status
        feature.status = target_status
        session.add(
            FeatureProvenance(
                feature_id=feature.id,
                source_type="manual",
                created_by=actor,
                metadata_={
                    "action": "bulk_status_update",
                    "actor": actor,
                    "batch_id": str(batch_id),
                    "previous_status": previous_status,
                    "target_status": target_status,
                },
            )
        )

    if changes_public_data:
        touch_layer_data(session, layer_id)
    session.commit()
    return FeatureStatusBatchResult(
        layer_id=layer_id,
        target_status=target_status,
        matched_count=len(features),
        updated_count=len(changed),
        batch_id=batch_id,
    )


def archive_feature(session: Session, feature_id: uuid.UUID) -> None:
    feature = session.get(Feature, feature_id)
    if feature is None:
        raise HTTPException(status_code=404, detail="Feature not found")
    _managed_layer(session, feature.layer_id)
    was_published = feature.status == "published"
    feature.status = "archived"
    feature.archived_at = datetime.now(UTC)
    if was_published:
        touch_layer_data(session, feature.layer_id)
    session.commit()


def _managed_layer(session: Session, layer_id: uuid.UUID) -> Layer:
    layer = session.scalar(
        select(Layer).where(Layer.id == layer_id, Layer.mode == "managed")
    )
    if layer is None:
        raise HTTPException(status_code=404, detail="Managed layer not found")
    return layer
