"""Checks actually run: the monitor "Test" button runs a real check, and the
workers can run inside the API process (RUN_WORKERS_IN_API) for $0 hosting."""

import asyncio
import secrets
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from httpx import ASGITransport, AsyncClient
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

import app.main as main_module
from app.checks.result import CheckResult
from app.main import app
from app.models.heartbeat import Heartbeat
from app.models.monitor import Monitor
from app.util.config import get_settings
from app.util.database import get_db_session
from app.util.redis import get_redis_client
from app.workers import in_process
from tests.conftest import dispose_test_engine, make_test_engine
from tests.test_status_pages_api import (
    FakeRedis,
    bearer,
    create_account,
    create_monitor,
    invite,
    sent_emails,
)

# --- the "Test" button ------------------------------------------------------------------


@pytest_asyncio.fixture(params=["sqlite", "postgres"])
async def world(request, tmp_path, monkeypatch) -> AsyncIterator[dict]:
    monkeypatch.setenv("JWT_SECRET", secrets.token_urlsafe(48))
    get_settings.cache_clear()
    sent_emails.clear()

    async def fake_send_email(kind: str, *, recipient: str, parameters: dict[str, str]) -> None:
        sent_emails.append((kind, recipient, parameters))

    monkeypatch.setattr("app.auth.service.send_email", fake_send_email)
    monkeypatch.setattr("app.organizations.service.send_email", fake_send_email)

    engine = await make_test_engine(request.param, tmp_path)
    sessions = async_sessionmaker(engine, expire_on_commit=False)

    async def override_session() -> AsyncIterator[AsyncSession]:
        async with sessions() as session:
            yield session

    redis = FakeRedis()
    app.dependency_overrides[get_db_session] = override_session
    app.dependency_overrides[get_redis_client] = lambda: redis
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        tag = uuid4().hex[:6]
        editor = await create_account(client, f"editor_{tag}@example.com")
        viewer = await create_account(client, f"viewer_{tag}@example.com")
        org = await client.post("/v1/organizations", json={"name": "Acme", "slug": f"acme-{tag}"}, headers=bearer(editor))
        org_id = org.json()["data"]["id"]
        await invite(client, org_id, editor, f"viewer_{tag}@example.com", "viewer", viewer)
        yield {
            "client": client,
            "sessions": sessions,
            "editor": editor,
            "viewer": viewer,
            "org_id": org_id,
            "monitor": await create_monitor(client, org_id, editor, "Customer API"),
        }
    app.dependency_overrides.clear()
    await dispose_test_engine(engine)
    get_settings.cache_clear()
    get_redis_client.cache_clear()


class FakeCheck:
    def __init__(self, result: CheckResult | None = None, delay: float = 0) -> None:
        self.result, self.delay = result, delay

    async def run(self) -> CheckResult:
        await asyncio.sleep(self.delay)
        assert self.result is not None
        return self.result


def use_check(monkeypatch, check) -> list:
    built: list = []

    def build(monitor):
        built.append(monitor.id)
        return check

    monkeypatch.setattr("app.monitors.service.build_check", build)
    return built


async def press_test(world, who="editor"):
    return await world["client"].post(f"/v1/monitors/{world['monitor']}/test", headers=bearer(world[who]))


async def test_the_button_runs_a_real_check_and_reports_it(world, monkeypatch):
    checked_at = datetime(2026, 11, 30, 9, 0, tzinfo=UTC)
    built = use_check(monkeypatch, FakeCheck(CheckResult(
        monitor_id=world["monitor"], status="down", response_time_ms=812,
        checked_at=checked_at, error_message="Unexpected status code: 503",
    )))
    resp = await press_test(world)
    assert resp.status_code == 200, resp.text
    data = resp.json()["data"]
    assert (data["status"], data["message"], data["response_time_ms"]) == ("down", "Unexpected status code: 503", 812)
    assert data["checked_at"].startswith("2026-11-30T09:00:00")
    assert built == [UUID(world["monitor"])]


async def test_a_test_changes_nothing(world, monkeypatch):
    use_check(monkeypatch, FakeCheck(CheckResult(
        monitor_id=world["monitor"], status="down", response_time_ms=5, checked_at=datetime.now(UTC),
    )))
    for _ in range(3):  # pressing "Test" on a down site must not open an incident
        await press_test(world)
    async with world["sessions"]() as s:
        assert await s.scalar(select(func.count()).select_from(Heartbeat)) == 0
        assert (await s.get(Monitor, UUID(world["monitor"]))).current_status == "pending"
    incidents = await world["client"].get(f"/v1/incidents?organization_id={world['org_id']}", headers=bearer(world["editor"]))
    assert incidents.json()["data"] == []


async def test_a_passing_check_says_so(world, monkeypatch):
    use_check(monkeypatch, FakeCheck(CheckResult(
        monitor_id=world["monitor"], status="up", response_time_ms=40, checked_at=datetime.now(UTC),
    )))
    data = (await press_test(world)).json()["data"]
    assert (data["status"], data["message"]) == ("up", "Check passed")


async def test_a_hanging_check_is_cut_off(world, monkeypatch):
    use_check(monkeypatch, FakeCheck(delay=5))
    monkeypatch.setattr("app.monitors.service.TEST_GRACE_SECONDS", -9.9)  # 10s timeout -> 0.1s
    data = (await press_test(world)).json()["data"]
    assert (data["status"], data["message"]) == ("down", "No answer within 10s")


async def test_untestable_types_and_viewers_are_refused(world, monkeypatch):
    def unsupported(monitor):
        raise ValueError("Unsupported monitor type: 'push'")

    monkeypatch.setattr("app.monitors.service.build_check", unsupported)
    assert (await press_test(world)).status_code == 422
    assert (await press_test(world, who="viewer")).status_code == 403


# --- workers inside the API -------------------------------------------------------------


async def test_a_crashing_worker_is_restarted():
    calls = 0

    async def flaky() -> None:
        nonlocal calls
        calls += 1
        raise RuntimeError("database blip")

    task = asyncio.create_task(in_process.keep_running("flaky", flaky, delay=0))
    while calls < 3:
        await asyncio.sleep(0)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert calls >= 3


async def test_workers_run_until_the_block_ends():
    started, stopped = [], []

    def worker(name):
        async def run() -> None:
            started.append(name)
            try:
                await asyncio.Event().wait()  # runs forever, like the real loops
            finally:
                stopped.append(name)

        return run

    async with in_process.workers_in_background({"a": worker("a"), "b": worker("b")}) as tasks:
        await asyncio.sleep(0)
        assert sorted(started) == ["a", "b"]
        assert not any(t.done() for t in tasks)
    assert sorted(stopped) == ["a", "b"]
    assert all(t.done() for t in tasks)


@pytest.mark.parametrize("enabled", [True, False])
async def test_the_setting_decides_whether_the_api_starts_them(monkeypatch, enabled):
    monkeypatch.setenv("RUN_WORKERS_IN_API", "true" if enabled else "false")
    get_settings.cache_clear()
    events: list[str] = []

    @asynccontextmanager
    async def fake_workers(workers=None, *, announce=True):
        name = "live-updates" if workers and "live-updates" in workers else "checks"
        events.append(f"started {name}")
        yield []
        events.append(f"stopped {name}")

    async def nothing() -> None:
        return None

    monkeypatch.setattr(main_module, "workers_in_background", fake_workers)
    monkeypatch.setattr(main_module, "dispose_engine", nothing)
    monkeypatch.setattr(main_module, "close_redis_client", nothing)
    try:
        async with main_module.lifespan(app):
            # Live updates always run; the checks only when the setting is on
            assert events == ["started live-updates"] + (["started checks"] if enabled else [])
        assert events[-1] == "stopped live-updates"
        assert ("stopped checks" in events) is enabled
    finally:
        get_settings.cache_clear()
