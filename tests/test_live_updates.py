"""Live updates: events reach browsers through Redis, or directly if Redis is down."""

import json
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
import pytest_asyncio
from fastapi.testclient import TestClient
from sqlalchemy.ext.asyncio import async_sessionmaker
from starlette.websockets import WebSocketDisconnect

from app.auth.errors import APIError
from app.checks.result import CheckResult
from app.main import app
from app.models.monitor import Monitor
from app.organizations.models import Organization
from app.websocket import events
from app.websocket.manager import manager
from app.websocket.router import WebSocketForbidden
from app.workers.check_worker import run_due_monitors
from tests.conftest import dispose_test_engine, make_test_engine

ORG = uuid4()


class RecordingRedis:
    def __init__(self, fail: bool = False) -> None:
        self.published: list[tuple[str, dict]] = []
        self.fail = fail

    async def publish(self, channel: str, message: str) -> int:
        if self.fail:
            raise ConnectionError("redis is down")
        self.published.append((channel, json.loads(message)))
        return 1


@pytest.fixture
def browser():
    socket = AsyncMock()
    manager.active_connections.setdefault(ORG, set()).add(socket)
    yield socket
    manager.disconnect(ORG, socket)


async def test_events_go_through_redis(monkeypatch, browser):
    redis = RecordingRedis()
    monkeypatch.setattr(events, "get_redis_client", lambda: redis)
    when = datetime(2026, 12, 1, 9, 0, tzinfo=UTC)
    monitor_id = uuid4()
    await events.publish_event(ORG, "monitor.checked", {"monitor_id": monitor_id, "checked_at": when})

    [(channel, payload)] = redis.published
    assert channel == f"org:{ORG}:events"
    assert payload["type"] == "monitor.checked"
    assert payload["data"] == {"monitor_id": str(monitor_id), "checked_at": "2026-12-01T09:00:00Z"}
    browser.send_json.assert_not_awaited()  # the forwarder delivers it, not the publisher


async def test_without_redis_this_process_still_delivers(monkeypatch, browser):
    monkeypatch.setattr(events, "get_redis_client", lambda: RecordingRedis(fail=True))
    await events.publish_event(ORG, "incident.opened", {"title": "API is down"})
    payload = browser.send_json.await_args[0][0]
    assert (payload["type"], payload["data"]["title"]) == ("incident.opened", "API is down")


async def test_publishing_never_raises(monkeypatch):
    def broken():
        raise RuntimeError("no redis configured")

    monkeypatch.setattr(events, "get_redis_client", broken)
    monkeypatch.setattr(manager, "broadcast_to_org", AsyncMock(side_effect=RuntimeError("boom")))
    await events.publish_event(ORG, "monitor.checked", {})  # no exception


class FakePubSub:
    def __init__(self, messages: list[dict]) -> None:
        self.messages = messages
        self.patterns: list[str] = []
        self.closed = False

    async def psubscribe(self, pattern: str) -> None:
        self.patterns.append(pattern)

    async def listen(self):
        for message in self.messages:
            yield message

    async def aclose(self) -> None:
        self.closed = True


async def test_the_forwarder_delivers_to_the_right_organization(monkeypatch, browser):
    other_org_socket = AsyncMock()
    other_org = uuid4()
    manager.active_connections.setdefault(other_org, set()).add(other_org_socket)
    payload = {"type": "monitor.checked", "data": {"status": "down"}}
    pubsub = FakePubSub([
        {"type": "psubscribe", "channel": b"org:*:events", "data": 1},
        {"type": "pmessage", "channel": f"org:{ORG}:events".encode(), "data": json.dumps(payload).encode()},
        {"type": "pmessage", "channel": b"org:not-a-uuid:events", "data": b"{}"},
        {"type": "pmessage", "channel": f"org:{ORG}:events".encode(), "data": b"not json"},
    ])
    monkeypatch.setattr(events, "get_redis_client", lambda: type("R", (), {"pubsub": lambda self: pubsub})())
    try:
        await events.forward_events()
    finally:
        manager.disconnect(other_org, other_org_socket)

    assert pubsub.patterns == ["org:*:events"]
    browser.send_json.assert_awaited_once_with(payload)
    other_org_socket.send_json.assert_not_awaited()
    assert pubsub.closed


# --- the worker announces checks and incidents --------------------------------------------


@pytest_asyncio.fixture(params=["sqlite", "postgres"])
async def sessions(request, tmp_path):
    engine = await make_test_engine(request.param, tmp_path)
    yield async_sessionmaker(engine, expire_on_commit=False)
    await dispose_test_engine(engine)


async def test_the_worker_announces_checks_and_incidents(sessions, monkeypatch):
    sent: list[tuple[str, dict]] = []

    async def record(organization_id, event_type, data):
        sent.append((event_type, data))

    monkeypatch.setattr("app.workers.check_worker.publish_event", record)
    async with sessions() as s:
        org = Organization(name="Acme", slug=f"acme-{uuid4().hex[:6]}")
        s.add(org)
        await s.flush()
        monitor = Monitor(
            organization_id=org.id, name="API", monitor_type="http", target="https://api.acme.com",
            check_interval_seconds=60, retry_count=0, next_check_at=datetime.now(UTC),
        )
        s.add(monitor)
        await s.commit()
        monitor_id = monitor.id

    clock = datetime.now(UTC) - timedelta(minutes=10)

    async def down(m: Monitor) -> CheckResult:
        nonlocal clock
        clock += timedelta(minutes=1)
        return CheckResult(monitor_id=str(m.id), status="down", response_time_ms=None, checked_at=clock, error_message="503")

    for _ in range(3):
        async with sessions() as s:
            (await s.get(Monitor, monitor_id)).next_check_at = clock
            await s.commit()
        await run_due_monitors(sessions, check=down, now=clock + timedelta(seconds=1))

    kinds = [kind for kind, _ in sent]
    assert kinds.count("monitor.checked") == 3
    assert kinds.count("incident.opened") == 1  # once, not on every failed check
    checked = [data for kind, data in sent if kind == "monitor.checked"]
    assert checked[-1]["status"] == "down" and checked[-1]["check_status"] == "down"
    [opened] = [data for kind, data in sent if kind == "incident.opened"]
    assert opened["monitor_name"] == "API" and opened["incident_id"] is not None


# --- refused connections say why --------------------------------------------------


@pytest.mark.parametrize(
    ("error", "code"),
    [
        (ValueError("Invalid JWT token"), 4401),
        (ValueError("Session revoked or expired"), 4401),
        (WebSocketForbidden("API key lacks the monitors:read scope"), 4403),
        (APIError(404, "organization_not_found", "Organization not found"), 4403),
    ],
)
def test_refused_connections_close_with_a_code(monkeypatch, error, code):
    async def refuse(token, organization_id):
        raise error

    monkeypatch.setattr("app.websocket.router._authenticate_ws", refuse)
    url = f"/v1/ws?token=x&organization_id={uuid4()}"
    with (
        TestClient(app) as client,
        client.websocket_connect(url) as ws,
        pytest.raises(WebSocketDisconnect) as info,
    ):
        ws.receive_text()
    assert info.value.code == code


