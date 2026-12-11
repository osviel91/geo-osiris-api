import json
import math
import uuid
from datetime import datetime
from time import perf_counter
from typing import Any

from fastapi import HTTPException
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.bbox_timing import BBoxTiming
from app.models import Feature, Layer
from app.pagination import clamp_limit, decode_cursor, encode_cursor
from app.schemas import (
    GeoJSONFeature,
    GeoJSONFeatureCollection,
    GeoJSONFeatureCollectionPage,
    LayerSummary,
)

DEFAULT_PRECISION = 9
MAX_PRECISION = 9
MAX_SIMPLIFY_DEGREES = 1.0


def list_layers(session: Session) -> list[LayerSummary]:
    statement = (
        select(Layer, func.count(Feature.id))
        .outerjoin(
            Feature, (Feature.layer_id == Layer.id) & (Feature.status == "published")
        )
        .where(Layer.enabled.is_(True))
        .group_by(Layer.id)
        .order_by(Layer.slug)
    )
    return [
        LayerSummary(
            id=str(layer.id),
            slug=layer.slug,
            name=layer.name,
            category=layer.category,
            mode=layer.mode,
            geometry_types=layer.geometry_types,
            enabled=layer.enabled,
            feature_count=count,
            revision=layer.revision,
            data_updated_at=layer.data_updated_at,
            updated_at=layer.updated_at,
        )
        for layer, count in session.execute(statement)
    ]


def list_compatibility_layers(session: Session) -> list[Layer]:
    return list(
        session.scalars(
            select(Layer).where(Layer.enabled.is_(True)).order_by(Layer.slug)
        )
    )


def get_layer_geojson(session: Session, slug: str) -> GeoJSONFeatureCollection:
    layer = session.scalar(
        select(Layer).where(Layer.slug == slug, Layer.enabled.is_(True))
    )
    if layer is None:
        raise HTTPException(status_code=404, detail="Layer not found")

    statement = (
        select(
            Feature.id,
            Feature.properties,
            Feature.status,
            Feature.updated_at,
            func.ST_AsGeoJSON(Feature.geometry).label("geometry_json"),
        )
        .where(
            Feature.layer_id == layer.id,
            Feature.status == "published",
            Feature.archived_at.is_(None),
        )
        .order_by(Feature.id)
    )
    features = [
        serialize_feature(layer, row) for row in session.execute(statement).mappings()
    ]
    return GeoJSONFeatureCollection(features=features)


def get_layer_features_page(
    session: Session,
    slug: str,
    limit: int,
    cursor: str | None,
    bbox: str | None,
    updated_since: datetime | None,
    precision: int = DEFAULT_PRECISION,
    simplify: float = 0.0,
    *,
    timing: BBoxTiming | None = None,
) -> GeoJSONFeatureCollectionPage:
    # DB + PostGIS ST_AsGeoJSON + driver/result fetch; not pure database CPU.
    if timing is not None:
        started = perf_counter()
        try:
            layer = session.scalar(
                select(Layer).where(Layer.slug == slug, Layer.enabled.is_(True))
            )
        finally:
            timing.db_fetch_ms = (perf_counter() - started) * 1000
    else:
        layer = session.scalar(
            select(Layer).where(Layer.slug == slug, Layer.enabled.is_(True))
        )
    if layer is None:
        raise HTTPException(status_code=404, detail="Layer not found")

    if not isinstance(precision, int) or not 0 <= precision <= MAX_PRECISION:
        raise HTTPException(status_code=422, detail="precision must be between 0 and 9")
    if not math.isfinite(simplify) or not 0.0 <= simplify <= MAX_SIMPLIFY_DEGREES:
        raise HTTPException(
            status_code=422, detail="simplify must be between 0 and 1 degrees"
        )

    limit = clamp_limit(limit)
    if timing is not None:
        timing.slug = layer.slug
        timing.limit = limit
        timing.precision = precision
        timing.simplify = simplify
    after = decode_cursor(cursor, {"id"})["id"] if cursor else None
    # Presentation-only: the stored Feature.geometry is never modified. The
    # spatial filter below still runs against the authoritative column.
    geometry = Feature.geometry
    if simplify > 0:
        geometry = func.ST_SimplifyPreserveTopology(Feature.geometry, simplify)
    statement = select(
        Feature.id,
        Feature.properties,
        Feature.status,
        Feature.updated_at,
        func.ST_AsGeoJSON(geometry, precision).label("geometry_json"),
    ).where(
        Feature.layer_id == layer.id,
        Feature.status == "published",
        Feature.archived_at.is_(None),
    )
    if after is not None:
        statement = statement.where(Feature.id > _feature_uuid(after))
    if bbox is not None:
        min_lon, min_lat, max_lon, max_lat = _parse_bbox(bbox)
        statement = statement.where(
            func.ST_Intersects(
                Feature.geometry,
                func.ST_MakeEnvelope(min_lon, min_lat, max_lon, max_lat, 4326),
            )
        )
    if updated_since is not None:
        statement = statement.where(Feature.updated_at >= updated_since)
    statement = statement.order_by(Feature.id).limit(limit + 1)

    if timing is not None:
        started = perf_counter()
        try:
            rows = list(session.execute(statement).mappings())
        finally:
            timing.db_fetch_ms += (perf_counter() - started) * 1000
    else:
        rows = list(session.execute(statement).mappings())
    next_cursor = None
    if len(rows) > limit:
        rows = rows[:limit]
        next_cursor = encode_cursor({"id": str(rows[-1]["id"])})
    if timing is not None:
        started = perf_counter()
        try:
            page = GeoJSONFeatureCollectionPage(
                features=[serialize_feature(layer, row) for row in rows],
                next_cursor=next_cursor,
            )
        finally:
            timing.feature_assembly_ms = (perf_counter() - started) * 1000
    else:
        page = GeoJSONFeatureCollectionPage(
            features=[serialize_feature(layer, row) for row in rows],
            next_cursor=next_cursor,
        )
    if timing is not None:
        timing.feature_count = len(page.features)
    return page


def _feature_uuid(value: Any) -> uuid.UUID:
    try:
        return uuid.UUID(str(value))
    except (TypeError, ValueError) as error:
        raise HTTPException(status_code=422, detail="Invalid cursor") from error


def _parse_bbox(bbox: str) -> tuple[float, float, float, float]:
    parts = bbox.split(",")
    if len(parts) != 4:
        raise HTTPException(
            status_code=422, detail="bbox must be minLon,minLat,maxLon,maxLat"
        )
    try:
        min_lon, min_lat, max_lon, max_lat = (float(part) for part in parts)
    except ValueError as error:
        raise HTTPException(
            status_code=422, detail="bbox values must be numbers"
        ) from error
    if not (
        -180 <= min_lon <= 180
        and -180 <= max_lon <= 180
        and -90 <= min_lat <= 90
        and -90 <= max_lat <= 90
    ):
        raise HTTPException(status_code=422, detail="bbox is outside WGS84 bounds")
    if min_lon >= max_lon or min_lat >= max_lat:
        raise HTTPException(status_code=422, detail="bbox is inverted")
    return min_lon, min_lat, max_lon, max_lat


def serialize_feature(layer: Layer, row: dict[str, Any]) -> GeoJSONFeature:
    properties = {
        **row["properties"],
        "id": str(row["id"]),
        "layer": layer.slug,
        "category": layer.category,
        "status": row["status"],
        "updated_at": row["updated_at"].isoformat(),
    }
    return GeoJSONFeature(
        id=str(row["id"]),
        geometry=json.loads(row["geometry_json"]),
        properties=properties,
    )
