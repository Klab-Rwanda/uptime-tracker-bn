"""Decorator to track specific functions/features for errors."""

import asyncio
import functools
import logging
from collections.abc import Callable
from datetime import UTC, datetime
from traceback import format_exception

logger = logging.getLogger(__name__)


def track_feature(feature_name: str):
    """Decorator: captures exceptions from the decorated function and reports
    them to UpTimeTracker under the given feature name.

    Works on both sync and async functions. The exception is re-raised after
    reporting so normal error handling is unaffected.
    """

    def decorator(func: Callable) -> Callable:
        if asyncio.iscoroutinefunction(func):

            @functools.wraps(func)
            async def async_wrapper(*args, **kwargs):
                try:
                    return await func(*args, **kwargs)
                except Exception as exc:
                    _report(feature_name, exc)
                    raise

            return async_wrapper

        @functools.wraps(func)
        def sync_wrapper(*args, **kwargs):
            try:
                return func(*args, **kwargs)
            except Exception as exc:
                _report(feature_name, exc)
                raise

        return sync_wrapper

    return decorator


def _report(feature_name: str, exc: Exception) -> None:
    stack_trace = "".join(format_exception(type(exc), exc, exc.__traceback__))
    event = {
        "project_id": getattr(_report, "_project_id", ""),
        "environment": getattr(_report, "_environment", "production"),
        "app_version": getattr(_report, "_app_version", None),
        "event_type": "error",
        "level": "error",
        "message": str(exc),
        "exception_type": f"{type(exc).__module__}.{type(exc).__qualname__}",
        "stack_trace": stack_trace,
        "feature": feature_name,
        "context": None,
        "timestamp": datetime.now(UTC),
    }
    enqueue = getattr(_report, "_enqueue", None)
    if enqueue is not None:
        try:
            enqueue(event)
        except Exception:
            logger.exception(
                "Failed to enqueue UpTimeTracker event for feature %s",
                feature_name,
            )
