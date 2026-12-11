import logging

from app.access_log import UvicornAccessQueryRedactionFilter

ACCESS_LOG_FORMAT = '%s - "%s %s HTTP/%s" %d'


def access_record(path: str, logger_name: str = "uvicorn.access") -> logging.LogRecord:
    return logging.LogRecord(
        name=logger_name,
        level=logging.INFO,
        pathname=__file__,
        lineno=1,
        msg=ACCESS_LOG_FORMAT,
        args=("127.0.0.1:12345", "GET", path, "1.1", 200),
        exc_info=None,
    )


def test_redacts_query_from_uvicorn_access_log() -> None:
    record = access_record("/api/v1/layers/demo/features?bbox=private&cursor=opaque")

    assert UvicornAccessQueryRedactionFilter().filter(record)
    rendered = record.getMessage()

    assert "bbox=" not in rendered
    assert "cursor=" not in rendered
    assert "GET /api/v1/layers/demo/features HTTP/1.1" in rendered
    assert "200" in rendered


def test_drops_unexpected_uvicorn_access_record_shape() -> None:
    record = logging.LogRecord(
        name="uvicorn.access",
        level=logging.INFO,
        pathname=__file__,
        lineno=1,
        msg="unparsed request with ?bbox=private",
        args=(),
        exc_info=None,
    )

    assert not UvicornAccessQueryRedactionFilter().filter(record)


def test_leaves_non_uvicorn_records_unchanged() -> None:
    record = access_record(
        "/api/v1/layers/demo/features?bbox=private", logger_name="app.bbox_timing"
    )
    original_args = record.args

    assert UvicornAccessQueryRedactionFilter().filter(record)
    assert record.args == original_args
