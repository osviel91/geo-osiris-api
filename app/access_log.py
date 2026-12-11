import logging


class UvicornAccessQueryRedactionFilter(logging.Filter):
    """Remove query strings from Uvicorn access-log records."""

    def filter(self, record: logging.LogRecord) -> bool:
        if record.name != "uvicorn.access":
            return True

        args = record.args
        if not isinstance(args, tuple) or len(args) < 3 or not isinstance(args[2], str):
            # Fail closed if Uvicorn changes its access-log record shape.
            return False

        path, separator, _query = args[2].partition("?")
        if separator:
            redacted_args = list(args)
            redacted_args[2] = path
            record.args = tuple(redacted_args)

        return True


def install_access_log_query_redaction() -> None:
    access_logger = logging.getLogger("uvicorn.access")
    if not any(
        isinstance(log_filter, UvicornAccessQueryRedactionFilter)
        for log_filter in access_logger.filters
    ):
        access_logger.addFilter(UvicornAccessQueryRedactionFilter())
