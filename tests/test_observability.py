"""Prometheus metrics: /metrics is protected when METRICS_TOKEN is set, and the
numbers the Grafana dashboard reads really move when things happen."""

import base64
import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import uuid4

import pytest
import pytest_asyncio
from httpx import ASGITransport, AsyncClient
from prometheus_client import REGISTRY
from sqlalchemy.ext.asyncio import async_sessionmaker

from app.checks.result import CheckResult
from app.main import app
from app.models.monitor import Monitor
from app.organizations.models import Organization
from app.services.notifications.delivery import InMemoryDeliveryStore
from app.services.notifications.dispatcher import process_due
from app.util.config import get_settings
from app.workers.check_worker import run_due_monitors
from tests.conftest import dispose_test_engine, make_test_engine

TOKEN = "s3cret-metrics-token"


def value(name: str, **labels: str) -> float:
    return REGISTRY.get_sample_value(name, labels) or 0.0


async def get_metrics(headers=None):
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        return await client.get("/metrics", headers=headers or {})


# --- who can read /metrics -------------------------------------------------------------


async def test_open_without_a_token(monkeypatch):
    monkeypatch.setenv("METRICS_TOKEN", "")
    get_settings.cache_clear()
    resp = await get_metrics()
    assert resp.status_code == 200
    assert "http_requests_total" in resp.text


@pytest.mark.parametrize(
    ("headers", "status"),
    [
        ({}, 401),
        ({"Authorization": "Bearer wrong"}, 401),
        ({"Authorization": f"Bearer {TOKEN}"}, 200),
        ({"Authorization": "Basic " + base64.b64encode(f"grafana:{TOKEN}".encode()).decode()}, 200),
        ({"Authorization": "Basic " + base64.b64encode(b"grafana:wrong").decode()}, 401),
        ({"Authorization": "Basic not-base64!!"}, 401),
    ],
)
async def test_locked_with_a_token(monkeypatch, headers, status):
    monkeypatch.setenv("METRICS_TOKEN", TOKEN)
    get_settings.cache_clear()
    try:
        resp = await get_metrics(headers)
        assert resp.status_code == status
        if status == 401:
            assert "http_requests_total" not in resp.text
    finally:
        get_settings.cache_clear()


# --- the numbers move -------------------------------------------------------------------


@pytest_asyncio.fixture(params=["sqlite", "postgres"])
async def sessions(request, tmp_path):
    engine = await make_test_engine(request.param, tmp_path)
    yield async_sessionmaker(engine, expire_on_commit=False)
    await dispose_test_engine(engine)


async def test_checks_and_incidents_are_counted(sessions):
    async with sessions() as s:
        org = Organization(name="Acme", slug=f"acme-{uuid4().hex[:6]}")
        s.add(org)
        await s.flush()
        monitor = Monitor(organization_id=org.id, name="API", monitor_type="tcp", target="db.acme.com:5432",
                          check_interval_seconds=60, retry_count=0, next_check_at=datetime.now(UTC))
        s.add(monitor)
        await s.commit()
        monitor_id = monitor.id

    before = (value("monitor_checks_total", type="tcp", result="down"),
              value("incidents_total", event="opened"),
              value("monitor_check_duration_seconds_count", type="tcp"))
    clock = datetime.now(UTC) - timedelta(minutes=10)

    async def down(m: Monitor) -> CheckResult:
        nonlocal clock
        clock += timedelta(minutes=1)
        return CheckResult(monitor_id=str(m.id), status="down", response_time_ms=None, checked_at=clock)

    for _ in range(3):
        async with sessions() as s:
            (await s.get(Monitor, monitor_id)).next_check_at = clock
            await s.commit()
        await run_due_monitors(sessions, check=down, now=clock + timedelta(seconds=1))

    assert value("monitor_checks_total", type="tcp", result="down") - before[0] == 3
    assert value("incidents_total", event="opened") - before[1] == 1
    assert value("monitor_check_duration_seconds_count", type="tcp") - before[2] == 3


async def test_alert_deliveries_are_counted_by_channel_and_outcome():
    store = InMemoryDeliveryStore()
    now = datetime.now(UTC)
    await store.create_if_absent(idempotency_key="a", channel_id="c1", payload={"channel_type": "slack"}, now=now)
    await store.create_if_absent(idempotency_key="b", channel_id="c2", payload={"channel_type": "<script>"}, now=now)
    before = value("alert_deliveries_total", channel="slack", outcome="sent")
    before_other = value("alert_deliveries_total", channel="other", outcome="sent")

    async def send(record) -> str:
        return "ok"

    await process_due(store, send, clock=lambda: now)
    assert value("alert_deliveries_total", channel="slack", outcome="sent") - before == 1
    # An unexpected channel type can't create new label values
    assert value("alert_deliveries_total", channel="other", outcome="sent") - before_other == 1


# --- the dashboard only uses metrics that exist ---------------------------------------------


def test_dashboard_queries_use_real_metric_names():
    dashboard = json.loads(Path("monitoring/grafana/dashboards/uptimetracker-overview.json").read_text())
    known = {metric.name for metric in REGISTRY.collect()}
    # Histograms and counters are exposed with suffixes
    known |= {f"{n}_total" for n in known} | {f"{n}_bucket" for n in known} | {f"{n}_count" for n in known}
    used = set()
    for panel in dashboard["panels"]:
        for target in panel["targets"]:
            for word in target["expr"].replace("(", " ").replace(")", " ").replace("{", " ").split():
                if word.startswith(("monitor_", "http_", "alert_", "incidents_", "push_", "scheduler_",
                                    "delivery_", "status_page_")) and "=" not in word:
                    used.add(word.split("[")[0])
    assert used and used <= known, used - known
