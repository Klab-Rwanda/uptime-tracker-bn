"""Platform admin API: only superusers, full CRUD on clients, members and users,
suspension that really locks a client out, and a log of every admin action."""

import json
import secrets
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.auth.models import User
from app.main import app
from app.models.heartbeat import Heartbeat
from app.models.incident import Incident
from app.models.monitor import Monitor
from app.util.config import get_settings
from app.util.database import get_db_session
from app.util.redis import get_redis_client
from app.workers.check_worker import run_due_monitors
from tests.conftest import dispose_test_engine, make_test_engine
from tests.helpers.projects import default_project
from tests.test_status_pages_api import (
    FakeRedis,
    bearer,
    create_account,
    create_monitor,
    sent_emails,
)

PASSWORD = "StrongPassword123!"


class PingableRedis(FakeRedis):
    async def ping(self) -> bool:
        return True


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

    redis = PingableRedis()
    app.dependency_overrides[get_db_session] = override_session
    app.dependency_overrides[get_redis_client] = lambda: redis
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        tag = uuid4().hex[:6]
        emails = {k: f"{k}_{tag}@example.com" for k in ("staff", "owner", "member", "other_staff")}
        tokens = {k: await create_account(client, e) for k, e in emails.items()}
        async with sessions() as s:
            for key in ("staff", "other_staff"):
                user = await s.scalar(select(User).where(User.email == emails[key]))
                user.is_superuser = True  # only ever set in the database
            await s.commit()
        org = await client.post("/v1/organizations", json={"name": "Acme", "slug": f"acme-{tag}"}, headers=bearer(tokens["owner"]))
        org_id = org.json()["data"]["id"]
        monitor_id = await create_monitor(client, org_id, tokens["owner"], "Customer API")
        yield {"client": client, "sessions": sessions, "tag": tag, "emails": emails, **tokens,
               "org_id": org_id, "monitor": monitor_id}
    app.dependency_overrides.clear()
    await dispose_test_engine(engine)
    get_settings.cache_clear()
    get_redis_client.cache_clear()


async def admin(world, method, path, json_body=None, who="staff", expect=200):
    resp = await world["client"].request(method, f"/v1/admin{path}", json=json_body, headers=bearer(world[who]))
    assert resp.status_code == expect, resp.text
    return resp.json() if resp.content else None


async def user_id(world, key) -> str:
    async with world["sessions"]() as s:
        return str(await s.scalar(select(User.id).where(User.email == world["emails"][key])))


# --- who can use it -------------------------------------------------------------------


@pytest.mark.parametrize("path", ["/stats", "/health", "/organizations", "/users", "/actions"])
async def test_everyone_else_gets_not_found(world, path):
    client = world["client"]
    resp = await client.get(f"/v1/admin{path}", headers=bearer(world["owner"]))
    assert (resp.status_code, resp.json()["error"]["code"]) == (404, "not_found")
    key = await client.post(
        "/v1/api-keys",
        json={"organization_id": world["org_id"], "name": "k", "scopes": ["monitors:read"]},
        headers=bearer(world["owner"]),
    )
    as_key = await client.get(f"/v1/admin{path}", headers={"Authorization": f"Bearer {key.json()['data']['key']}"})
    assert as_key.status_code == 404


# --- overview and health ------------------------------------------------------------------


async def test_stats_and_health(world):
    stats = (await admin(world, "GET", "/stats"))["data"]
    assert (stats["organizations"], stats["users"], stats["monitors"]) == (1, 4, 1)
    assert stats["new_users_last_7d"] == 4

    health = (await admin(world, "GET", "/health"))["data"]
    assert (health["database"], health["redis"]) == ("ok", "ok")
    assert health["last_check_at"] is None and health["workers_in_api"] is False


# --- clients ------------------------------------------------------------------------------


async def test_list_search_and_detail(world):
    await admin(world, "POST", "/organizations", {"name": "Zeta Ltd", "owner_email": world["emails"]["member"]}, expect=201)
    everyone = await admin(world, "GET", "/organizations?limit=1")
    assert (everyone["meta"]["total"], len(everyone["data"])) == (2, 1)
    found = (await admin(world, "GET", "/organizations?q=acm"))["data"]
    assert [o["name"] for o in found] == ["Acme"]
    assert (found[0]["owner_email"], found[0]["members"], found[0]["monitors"]) == (world["emails"]["owner"], 1, 1)

    detail = (await admin(world, "GET", f"/organizations/{world['org_id']}"))["data"]
    assert [m["email"] for m in detail["member_list"]] == [world["emails"]["owner"]]
    assert [m["name"] for m in detail["monitor_list"]] == ["Customer API"]
    await admin(world, "GET", f"/organizations/{uuid4()}", expect=404)


async def test_create_update_delete_a_client(world):
    created = (await admin(world, "POST", "/organizations", {"name": "Beta", "slug": f"beta-{world['tag']}", "owner_email": world["emails"]["member"]}, expect=201))["data"]
    assert created["owner_email"] == world["emails"]["member"]
    await admin(world, "POST", "/organizations", {"name": "X", "owner_email": "nobody@example.com"}, expect=404)
    await admin(world, "POST", "/organizations", {"name": "X", "slug": f"beta-{world['tag']}", "owner_email": world["emails"]["member"]}, expect=409)

    updated = (await admin(world, "PATCH", f"/organizations/{created['id']}", {"name": "Beta Inc"}))["data"]
    assert updated["name"] == "Beta Inc"
    await admin(world, "PATCH", f"/organizations/{created['id']}", {"slug": f"acme-{world['tag']}"}, expect=409)

    await admin(world, "DELETE", f"/organizations/{created['id']}?confirm=Beta", expect=422)  # wrong name
    await admin(world, "DELETE", f"/organizations/{created['id']}?confirm=Beta%20Inc", expect=204)
    await admin(world, "GET", f"/organizations/{created['id']}", expect=404)


async def test_suspension_locks_a_client_out_completely(world):
    client, slug = world["client"], f"acme-{world['tag']}"
    page = await client.post(
        "/v1/status-pages",
        json={"organization_id": world["org_id"], "title": "Acme Status", "slug": slug,
              "groups": [{"name": "All", "monitor_ids": [world["monitor"]]}]},
        headers=bearer(world["owner"]),
    )
    assert page.status_code == 201
    assert (await client.get(f"/status/{slug}")).status_code == 200  # cached now

    data = (await admin(world, "POST", f"/organizations/{world['org_id']}/suspend", {"reason": "Unpaid invoice"}))["data"]
    assert (data["suspended"], data["suspended_reason"]) == (True, "Unpaid invoice")

    blocked = await client.get(f"/v1/monitors?organization_id={world['org_id']}", headers=bearer(world["owner"]))
    assert (blocked.status_code, blocked.json()["error"]["code"]) == (403, "organization_suspended")
    listed = await client.get("/v1/organizations", headers=bearer(world["owner"]))
    assert listed.json()["data"][0]["suspended"] is True  # members can see why
    assert (await client.get(f"/status/{slug}")).status_code == 404  # cache cleared too

    async with world["sessions"]() as s:
        (await s.get(Monitor, UUID(world["monitor"]))).next_check_at = datetime.now(UTC) - timedelta(minutes=1)
        await s.commit()
    assert await run_due_monitors(world["sessions"], check=None) == 0  # not even attempted

    await admin(world, "POST", f"/organizations/{world['org_id']}/unsuspend")
    assert (await client.get(f"/v1/monitors?organization_id={world['org_id']}", headers=bearer(world["owner"]))).status_code == 200
    await admin(world, "POST", f"/organizations/{world['org_id']}/unsuspend", expect=409)


async def test_unsuspending_restarts_push_clocks(world):
    push = await world["client"].post(
        "/v1/monitors",
        json={"organization_id": world["org_id"], "name": "Backup", "type": "push", "target": "job", "interval_seconds": 3600,
              "project_id": await default_project(world["client"], world["org_id"], bearer(world["owner"]))},
        headers=bearer(world["owner"]),
    )
    await admin(world, "POST", f"/organizations/{world['org_id']}/suspend", {"reason": "Abuse check"})
    blocked = await world["client"].post(f"/v1/push/{push.json()['data']['push_token']}")
    assert (blocked.status_code, blocked.json()["error"]["code"]) == (403, "organization_suspended")
    await admin(world, "POST", f"/organizations/{world['org_id']}/unsuspend")
    async with world["sessions"]() as s:
        m = await s.get(Monitor, UUID(push.json()["data"]["id"]))
        last = m.last_push_at if m.last_push_at.tzinfo else m.last_push_at.replace(tzinfo=UTC)
    assert datetime.now(UTC) - last < timedelta(minutes=1)  # not instantly "late"


# --- members ------------------------------------------------------------------------------------


async def test_member_crud_and_ownership_rules(world):
    org, member_id, owner_id = world["org_id"], await user_id(world, "member"), await user_id(world, "owner")
    added = (await admin(world, "POST", f"/organizations/{org}/members", {"email": world["emails"]["member"], "role": "viewer"}, expect=201))["data"]
    assert {m["email"]: m["role"] for m in added["member_list"]}[world["emails"]["member"]] == "viewer"
    await admin(world, "POST", f"/organizations/{org}/members", {"email": world["emails"]["member"], "role": "viewer"}, expect=409)
    await admin(world, "POST", f"/organizations/{org}/members", {"email": world["emails"]["member"], "role": "owner"}, expect=422)

    await admin(world, "PATCH", f"/organizations/{org}/members/{member_id}", {"role": "editor"})
    await admin(world, "PATCH", f"/organizations/{org}/members/{owner_id}", {"role": "viewer"}, expect=409)
    await admin(world, "DELETE", f"/organizations/{org}/members/{owner_id}", expect=409)

    moved = (await admin(world, "POST", f"/organizations/{org}/transfer-ownership", {"user_id": member_id}))["data"]
    roles = {m["email"]: m["role"] for m in moved["member_list"]}
    assert (roles[world["emails"]["member"]], roles[world["emails"]["owner"]]) == ("owner", "admin")
    await admin(world, "DELETE", f"/organizations/{org}/members/{owner_id}")  # no longer the owner
    await admin(world, "DELETE", f"/organizations/{org}/members/{owner_id}", expect=404)


# --- users ---------------------------------------------------------------------------------


async def test_user_crud(world):
    created = (await admin(world, "POST", "/users", {"email": "New.Person@Example.com", "full_name": "New Person", "password": PASSWORD}, expect=201))["data"]
    assert (created["email"], created["is_email_verified"], created["is_superuser"]) == ("new.person@example.com", True, False)
    await admin(world, "POST", "/users", {"email": "new.person@example.com", "full_name": "Again", "password": PASSWORD}, expect=409)
    await admin(world, "POST", "/users", {"email": "x@example.com", "full_name": "X", "password": "short"}, expect=422)
    await admin(world, "PATCH", f"/users/{created['id']}", {"is_superuser": True}, expect=422)  # never via the API

    login = await world["client"].post("/v1/auth/login", json={"email": "new.person@example.com", "password": PASSWORD})
    assert login.status_code == 200
    listing = await admin(world, "GET", "/users?q=new.person")
    assert [u["email"] for u in listing["data"]] == ["new.person@example.com"]
    assert listing["data"][0]["last_login_at"] is not None

    await admin(world, "DELETE", f"/users/{created['id']}", expect=204)
    await admin(world, "GET", f"/users/{created['id']}", expect=404)


async def test_deactivating_logs_the_user_out_everywhere(world):
    member_id = await user_id(world, "member")
    assert (await world["client"].get("/v1/auth/me", headers=bearer(world["member"]))).status_code == 200
    detail = (await admin(world, "PATCH", f"/users/{member_id}", {"is_active": False}))["data"]
    assert detail["is_active"] is False
    assert (await world["client"].get("/v1/auth/me", headers=bearer(world["member"]))).status_code == 401
    login = await world["client"].post("/v1/auth/login", json={"email": world["emails"]["member"], "password": PASSWORD})
    assert login.status_code != 200
    await admin(world, "PATCH", f"/users/{member_id}", {"is_active": True})


async def test_nobody_can_lock_the_platform_out(world):
    me, other_admin = await user_id(world, "staff"), await user_id(world, "other_staff")
    for target in (me, other_admin):
        await admin(world, "PATCH", f"/users/{target}", {"is_active": False}, expect=409)
        await admin(world, "DELETE", f"/users/{target}", expect=409)


async def test_an_owner_cant_be_deleted_before_transferring(world):
    resp = await world["client"].delete(f"/v1/admin/users/{await user_id(world, 'owner')}", headers=bearer(world["staff"]))
    assert resp.status_code == 409
    assert "Acme" in resp.json()["error"]["message"]


# --- the activity log --------------------------------------------------------------------------


async def test_every_admin_action_is_logged_without_secrets(world):
    await admin(world, "POST", "/users", {"email": "logged@example.com", "full_name": "Logged", "password": PASSWORD}, expect=201)
    await admin(world, "POST", f"/organizations/{world['org_id']}/suspend", {"reason": "Test"})
    await admin(world, "POST", f"/organizations/{world['org_id']}/unsuspend")

    body = await admin(world, "GET", "/actions?limit=2")
    assert [a["action"] for a in body["data"]] == ["organization.unsuspended", "organization.suspended"]
    assert body["data"][0]["actor_email"] == world["emails"]["staff"]
    assert body["next_before"] is not None
    older = await admin(world, "GET", "/actions?before=" + body["next_before"].replace("+", "%2B"))
    assert [a["action"] for a in older["data"]] == ["user.created"]
    assert PASSWORD not in json.dumps(older)


# --- charts ----------------------------------------------------------------------------------


async def add_checks(world, statuses, at):
    async with world["sessions"]() as s:
        for i, status in enumerate(statuses):
            s.add(Heartbeat(monitor_id=UUID(world["monitor"]), status=status, response_time_ms=50,
                            checked_at=at + timedelta(seconds=i)))
        await s.commit()


async def test_checks_per_hour_with_failures(world):
    hour = datetime.now(UTC).replace(minute=0, second=0, microsecond=0)
    await add_checks(world, ["up", "up", "down"], hour - timedelta(hours=2) + timedelta(minutes=10))
    await add_checks(world, ["up"], hour - timedelta(days=3))  # outside 24h

    chart = (await admin(world, "GET", "/charts/checks?period=24h"))["data"]
    assert (chart["bucket"], len(chart["points"])) == ("hour", 24)
    two_hours_ago = chart["points"][-3]
    assert two_hours_ago["start"].startswith((hour - timedelta(hours=2)).strftime("%Y-%m-%dT%H:00:00"))
    assert (two_hours_ago["checks"], two_hours_ago["failed"]) == (3, 1)
    # Every other hour is there, as zero: a gap means the workers stopped
    assert sum(p["checks"] for p in chart["points"]) == 3

    week = (await admin(world, "GET", "/charts/checks?period=7d"))["data"]
    assert (len(week["points"]), sum(p["checks"] for p in week["points"])) == (168, 4)


async def test_incidents_per_day(world):
    today = datetime.now(UTC).replace(hour=0, minute=0, second=0, microsecond=0)
    async with world["sessions"]() as s:
        for days_ago, resolved in ((1, True), (1, False), (5, True)):
            started = today - timedelta(days=days_ago) + timedelta(hours=3)
            s.add(Incident(
                organization_id=UUID(world["org_id"]), monitor_id=UUID(world["monitor"]),
                title="Customer API is down", status="resolved" if resolved else "open",
                started_at=started, resolved_at=started + timedelta(hours=1) if resolved else None,
            ))
        await s.commit()

    chart = (await admin(world, "GET", "/charts/incidents?period=7d"))["data"]
    assert (chart["bucket"], len(chart["points"])) == ("day", 7)
    yesterday, five_days_ago = chart["points"][-2], chart["points"][-6]
    assert (yesterday["opened"], yesterday["resolved"]) == (2, 1)
    assert (five_days_ago["opened"], five_days_ago["resolved"]) == (1, 1)
    assert len((await admin(world, "GET", "/charts/incidents?period=90d"))["data"]["points"]) == 90


@pytest.mark.parametrize("path", ["/charts/checks?period=1y", "/charts/incidents?period=24h"])
async def test_chart_periods_are_checked(world, path):
    await admin(world, "GET", path, expect=422)


async def test_charts_are_admin_only(world):
    resp = await world["client"].get("/v1/admin/charts/checks", headers=bearer(world["owner"]))
    assert resp.status_code == 404
