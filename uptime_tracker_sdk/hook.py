"""sys.excepthook integration — capture unhandled crashes."""

import logging
import sys
import traceback
from collections.abc import Callable
from datetime import UTC, datetime

logger = logging.getLogger(__name__)


def install_exception_hook(enqueue_callback: Callable[[dict], None]) -> None:
    """Replace sys.excepthook so unhandled exceptions are reported to UpTimeTracker."""
    original_hook = sys.excepthook

    def _hook(exc_type, exc_value, exc_traceback) -> None:
        try:
            stack_trace = "".join(traceback.format_exception(exc_type, exc_value, exc_traceback))
            event = {
                "project_id": getattr(_hook, "_project_id", ""),
                "environment": getattr(_hook, "_environment", "production"),
                "app_version": getattr(_hook, "_app_version", None),
                "event_type": "exception",
                "level": "critical",
                "message": str(exc_value),
                "exception_type": f"{exc_type.__module__}.{exc_type.__qualname__}",
                "stack_trace": stack_trace,
                "feature": None,
                "context": None,
                "timestamp": datetime.now(UTC),
            }
            enqueue_callback(event)
        except Exception:
            logger.exception("Failed to enqueue an unhandled exception for UpTimeTracker")
        finally:
            # Also call the original hook so Python still prints the traceback
            original_hook(exc_type, exc_value, exc_traceback)


def uninstall_exception_hook() -> None:
    """Restore the default excepthook (best-effort; original hook is not stored)."""
    sys.excepthook = sys.__excepthook__
