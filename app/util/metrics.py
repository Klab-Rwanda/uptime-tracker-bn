import base64
import hmac
import time

from fastapi import FastAPI, Request, Response
from prometheus_client import (
    CONTENT_TYPE_LATEST,
    Counter,
    Gauge,
    Histogram,
    generate_latest,
)
from starlette.middleware.base import BaseHTTPMiddleware

from app.util.config import get_settings

REQUESTS = Counter(
    "http_requests_total",
    "Total HTTP requests",
    ["method", "path", "status"],
)

LATENCY = Histogram(
    "http_request_duration_seconds",
    "HTTP request duration in seconds",
    ["method", "path"],
    buckets=(0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1, 2.5, 5, 10),
)

CHECKS = Counter(
    "monitor_checks_total",
    "Stored check results",
    ["type", "result"],
)
CHECK_DURATION = Histogram(
    "monitor_check_duration_seconds",
    "How long one check took, retries included",
    ["type"],
    buckets=(0.05, 0.1, 0.25, 0.5, 1, 2.5, 5, 10, 30, 60, 120),
)
PUSHES = Counter(
    "push_heartbeats_total",
    "Heartbeats received from push monitors' jobs",
    ["result"],
)
INCIDENTS = Counter(
    "incidents_total",
    "Incidents opened or resolved",
    ["event"],
)
SCHEDULER_LAST_RUN = Gauge(
    "scheduler_last_run_timestamp_seconds",
    "When the scheduler last finished a round",
)
SCHEDULER_RUN_DURATION = Histogram(
    "scheduler_run_duration_seconds",
    "How long one scheduler round took",
    buckets=(0.1, 0.5, 1, 2.5, 5, 10, 30, 60, 120),
)

DELIVERIES = Counter(
    "alert_deliveries_total",
    "Alert delivery attempts and how they ended",
    ["channel", "outcome"],
)
DELIVERY_LAST_RUN = Gauge(
    "delivery_worker_last_run_timestamp_seconds",
    "When the alert delivery worker last finished a round",
)


class MetricsMiddleware(BaseHTTPMiddleware):
    async def dispatch(self, request: Request, call_next):
      
        if request.url.path == "/metrics":
            return await call_next(request)

        start = time.perf_counter()
        status = 500
        try:
            response = await call_next(request)
            status = response.status_code
            return response
        finally:
          
          
            route = request.scope.get("route")
            path = getattr(route, "path", "unmatched")
            elapsed = time.perf_counter() - start
            REQUESTS.labels(request.method, path, str(status)).inc()
            LATENCY.labels(request.method, path).observe(elapsed)


def _token_matches(header: str, token: str) -> bool:
    scheme, _, value = header.partition(" ")
    if scheme.lower() == "bearer":
        given = value.strip()
    elif scheme.lower() == "basic":
        try:
            given = base64.b64decode(value.strip(), validate=True).decode().partition(":")[2]
        except ValueError:
            return False
    else:
        return False
    return hmac.compare_digest(given.encode(), token.encode())


async def metrics_endpoint(request: Request) -> Response:
    token = get_settings().metrics_token.get_secret_value()
    if token and not _token_matches(request.headers.get("authorization", ""), token):
      
        return Response(status_code=401, headers={"WWW-Authenticate": 'Bearer realm="metrics"'})
    return Response(generate_latest(), media_type=CONTENT_TYPE_LATEST)


def register_metrics(app: FastAPI) -> None:
    app.add_middleware(MetricsMiddleware)
    app.add_api_route(
        "/metrics", metrics_endpoint, methods=["GET"], include_in_schema=False
    )
