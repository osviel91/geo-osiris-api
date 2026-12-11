import json
import logging
from dataclasses import asdict, dataclass
from time import perf_counter

from fastapi import FastAPI, Request
from starlette.datastructures import Headers
from starlette.types import Message, Receive, Scope, Send

logger = logging.getLogger(__name__)
FEATURES_PATH = "/api/v1/layers/{slug}/features"


@dataclass(slots=True)
class BBoxTiming:
    slug: str | None = None
    limit: int | None = None
    precision: int | None = None
    simplify: float | None = None
    feature_count: int | None = None
    db_fetch_ms: float | None = None
    feature_assembly_ms: float | None = None


class TimedAPI(FastAPI):
    # Wrap ServerErrorMiddleware and GZip to see 500s and count post-GZip bytes.
    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if (
            scope["type"] != "http"
            or scope["method"] != "GET"
            or not scope["path"].endswith("/features")
            or "bbox" not in Request(scope).query_params
        ):
            return await super().__call__(scope, receive, send)

        started = perf_counter()
        timing = BBoxTiming()
        scope["bbox_timing"] = timing
        response_bytes = 0
        status = encoding = None

        async def timed_send(message: Message) -> None:
            nonlocal status, encoding, response_bytes
            await send(message)
            if message["type"] == "http.response.start":
                status = message["status"]
                encoding = Headers(raw=message.get("headers", [])).get(
                    "content-encoding"
                )
            elif message["type"] == "http.response.body":
                response_bytes += len(message.get("body", b""))
                if (
                    not message.get("more_body")
                    and getattr(scope.get("route"), "path", None) == FEATURES_PATH
                ):
                    event = {
                        "event": "bbox_features_timing",
                        "app_ms": (perf_counter() - started) * 1000,
                        "status": status,
                        "response_bytes": response_bytes,
                        "content_encoding": encoding,
                        **asdict(timing),
                    }
                    logger.info(json.dumps(event))

        await super().__call__(scope, receive, timed_send)
