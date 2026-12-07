"""Python logging.Handler that captures error records for UpTimeTracker."""

import logging
from datetime import UTC, datetime
from traceback import format_exception


class SDKLogHandler(logging.Handler):
    """Attach to the root logger to capture logger.error / logger.exception."""

    def __init__(self, enqueue_callback) -> None:
        super().__init__(level=logging.ERROR)
        self._enqueue = enqueue_callback

    def emit(self, record: logging.LogRecord) -> None:
        try:
            exc_info = record.exc_info
            stack_trace = None
            exception_type = None
            if exc_info is not None:
                exc_type, exc_value, exc_traceback = exc_info
                if exc_type is not None and exc_value is not None:
                    exception_type = (
                        f"{exc_type.__module__}.{exc_type.__qualname__}"
                    )
                    stack_trace = "".join(
                        format_exception(exc_type, exc_value, exc_traceback)
                    )

            event = {
                "project_id": getattr(self, "_project_id", ""),
                "environment": getattr(self, "_environment", "production"),
                "app_version": getattr(self, "_app_version", None),
                "event_type": "error",
                "level": record.levelname.lower(),
                "message": record.getMessage(),
                "exception_type": exception_type,
                "stack_trace": stack_trace,
                "feature": None,
                "context": {
                    "logger": record.name,
                    "module": record.module,
                    "function": record.funcName,
                    "line": record.lineno,
                },
                "timestamp": datetime.now(UTC),
            }
            self._enqueue(event)
        except Exception:  # noqa: BLE001 - keep telemetry failures out of application logging
            self.handleError(record)
