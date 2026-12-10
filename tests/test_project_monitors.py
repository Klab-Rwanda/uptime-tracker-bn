"""Projects have a URL, monitors belong to a project, and the batch endpoint
creates one monitor per selected type, all together or not at all."""

import secrets
from collections.abc import AsyncIterator
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from httpx import ASGITransport, AsyncClient
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.main import app
from app.models.monitor import Monitor
from app.util.config import get_settings
from app.util.database import get_db_session
from app.util.redis import get_redis_client
from tests.conftest import dispose_test_engine, make_test_engine
from tests.test_status_pages_api import (
    FakeRedis,
    bearer,
    create_account,
    invite,
    sent_emails,
)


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
        owner = await create_account(client, f"owner_{tag}@example.com")
        viewer = await create_account(client, f"viewer_{tag}@example.com")
        outsider = await create_account(client, f"out_{tag}@example.com")
        org = await client.post("/v1/organizations", json={"name": "Acme", "slug": f"acme-{tag}"}, headers=bearer(owner))
        org_id = org.json()["data"]["id"]
        await invite(client, org_id, owner, f"viewer_{tag}@example.com", "viewer", viewer)
        other = await client.post("/v1/organizations", json={"name": "Other", "slug": f"other-{tag}"}, headers=bearer(outsider))
        yield {"client": client, "sessions": sessions, "org_id": org_id, "other_org": other.json()["data"]["id"],
               "owner": owner, "viewer": viewer, "outsider": outsider}
    app.dependency_overrides.clear()
    await dispose_test_engine(engine)
    get_settings.cache_clear()
    get_redis_client.cache_clear()


async def project(world, url="https://shop.acme.com/health?x=1", who="owner", org=None, expect=201) -> dict:
    body = {"organization_id": org or world["org_id"], "name": f"Shop {uuid4().hex[:4]}"}
    if url is not None:
        body["url"] = url
    resp = await world["client"].post("/v1/projects", json=body, headers=bearer(world[who]))
    assert resp.status_code == expect, resp.text
    return resp.json().get("data", resp.json())


async def monitor_count(world) -> int:
    async with world["sessions"]() as s:
        return int(await s.scalar(select(func.count()).select_from(Monitor)) or 0)


# --- project URLs ---------------------------------------------------------------------


async def test_projects_store_their_url(world):
    created = await project(world, url="  https://shop.acme.com/  ")
    assert created["url"] == "https://shop.acme.com/"
    listed = await world["client"].get(f"/v1/projects?organization_id={world['org_id']}", headers=bearer(world["viewer"]))
    assert listed.json()["data"][0]["url"] == "https://shop.acme.com/"


async def test_a_project_without_url_is_still_valid(world):
    created = await project(world, url=None)
    assert created["url"] is None


@pytest.mark.parametrize(
    "url",
    ["ftp://shop.acme.com", "shop.acme.com", "https://", "https://user:pw@shop.acme.com",
     "https://shop acme.com", "https://shop.acme.com:99999", "https://x.com/" + "a" * 2100],
)
async def test_bad_urls_are_refused(world, url):
    await project(world, url=url, expect=422)


async def test_update_sets_keeps_and_clears_the_url(world):
    p = await project(world)
    client, headers, path = world["client"], bearer(world["owner"]), f"/v1/projects/{p['id']}"
    renamed = await client.patch(path, json={"name": "Renamed"}, headers=headers)
    assert (renamed.json()["data"]["name"], renamed.json()["data"]["url"]) == ("Renamed", p["url"])  # url kept
    moved = await client.patch(path, json={"url": "http://new.acme.com"}, headers=headers)
    assert moved.json()["data"]["url"] == "http://new.acme.com"
    cleared = await client.patch(path, json={"url": None}, headers=headers)
    assert cleared.json()["data"]["url"] is None
    for bad in ({}, {"name": None}, {"url": "ftp://x"}):
        assert (await client.patch(path, json=bad, headers=headers)).status_code == 422


# --- one monitor ---------------------------------------------------------------------------


async def create_one(world, body, who="owner"):
    return await world["client"].post("/v1/monitors", json={"organization_id": world["org_id"], **body}, headers=bearer(world[who]))


async def test_a_monitor_needs_a_project(world):
    resp = await create_one(world, {"name": "Site", "type": "https", "target": "https://acme.com"})
    assert resp.status_code == 422


async def test_the_project_must_belong_to_the_organization(world):
    foreign = await project(world, who="outsider", org=world["other_org"])
    resp = await create_one(world, {"project_id": foreign["id"], "name": "Site", "type": "dns"})
    assert (resp.status_code, resp.json()["error"]["code"]) == (404, "project_not_found")
    missing = await create_one(world, {"project_id": str(uuid4()), "name": "Site", "type": "dns"})
    assert missing.status_code == 404


async def test_the_project_must_have_a_url(world):
    p = await project(world, url=None)
    resp = await create_one(world, {"project_id": p["id"], "name": "Site", "type": "dns"})
    assert (resp.status_code, resp.json()["error"]["code"]) == (422, "project_url_required")


@pytest.mark.parametrize(
    ("body", "type_", "target"),
    [
        ({"type": "https"}, "https", "https://shop.acme.com/health?x=1"),
        ({"type": "dns"}, "dns", "shop.acme.com"),
        ({"type": "tcp", "port": 5432}, "tcp", "shop.acme.com:5432"),
    ],
)
async def test_targets_come_from_the_project_url(world, body, type_, target):
    p = await project(world)
    resp = await create_one(world, {"project_id": p["id"], "name": "Check", **body})
    assert resp.status_code == 201, resp.text
    assert (resp.json()["data"]["type"], resp.json()["data"]["target"]) == (type_, target)


async def test_a_typed_in_target_still_wins_and_tcp_needs_a_port(world):
    p = await project(world)
    typed = await create_one(world, {"project_id": p["id"], "name": "Other", "type": "https", "target": "https://status.acme.com"})
    assert typed.json()["data"]["target"] == "https://status.acme.com"
    no_port = await create_one(world, {"project_id": p["id"], "name": "DB", "type": "tcp"})
    assert no_port.status_code == 422


# --- the batch ---------------------------------------------------------------------------


async def batch(world, project_id, monitors, who="owner", headers=None):
    return await world["client"].post(
        "/v1/monitors/batch",
        json={"organization_id": world["org_id"], "project_id": project_id, "monitors": monitors},
        headers=headers or bearer(world[who]),
    )


async def test_one_monitor_per_selected_type(world):
    p = await project(world)
    resp = await batch(world, p["id"], [
        {"type": "https"}, {"type": "tcp", "port": 5432}, {"type": "dns"}, {"type": "sdk"},
    ])
    assert resp.status_code == 201, resp.text
    made = {m["type"]: m for m in resp.json()["data"]}
    assert set(made) == {"https", "tcp", "dns", "push"}  # "sdk" is a push monitor
    assert made["https"]["target"] == "https://shop.acme.com/health?x=1"
    assert made["tcp"]["target"] == "shop.acme.com:5432"
    assert made["dns"]["target"] == "shop.acme.com"
    assert made["tcp"]["name"] == f"{p['name']} TCP 5432"
    assert all(m["project_id"] == p["id"] for m in made.values())
    # The server generates the heartbeat token and returns it once created
    push = made["push"]
    assert len(push["push_token"]) >= 40 and push["push_path"] == f"/v1/push/{push['push_token']}"
    assert push["heartbeat_url"] == f"http://test{push['push_path']}"
    assert all(m["push_token"] is None for t, m in made.items() if t != "push")


async def test_an_http_project_gets_an_http_monitor(world):
    p = await project(world, url="http://legacy.acme.com")
    resp = await batch(world, p["id"], [{"type": "https"}])
    data = resp.json()["data"][0]
    assert (data["type"], data["target"]) == ("http", "http://legacy.acme.com/")


async def test_names_and_settings_can_be_given(world):
    p = await project(world)
    resp = await batch(world, p["id"], [{"type": "dns", "name": "Shop DNS", "interval_seconds": 300}])
    data = resp.json()["data"][0]
    assert (data["name"], data["interval_seconds"]) == ("Shop DNS", 300)


@pytest.mark.parametrize(
    "monitors",
    [
        [],
        [{"type": "tcp"}],  # no port
        [{"type": "dns", "port": 53}],  # only tcp takes a port
        [{"type": "dns"}, {"type": "dns"}],
        [{"type": "tcp", "port": 80}, {"type": "tcp", "port": 80}],
        [{"type": "http"}, {"type": "https"}],
        [{"type": "ftp"}],
        [{"type": "dns", "name": f"n{i}"} for i in range(11)],
    ],
)
async def test_bad_batches_are_refused_and_create_nothing(world, monitors):
    p = await project(world)
    resp = await batch(world, p["id"], monitors)
    assert resp.status_code == 422, resp.text
    assert await monitor_count(world) == 0


async def test_one_bad_monitor_rolls_back_the_whole_batch(world):
    p = await project(world)
    foreign_channel = str(uuid4())  # not a channel of this organization
    resp = await batch(world, p["id"], [
        {"type": "https"}, {"type": "dns"}, {"type": "tcp", "port": 22, "notification_channel_ids": [foreign_channel]},
    ])
    assert resp.status_code in (404, 422), resp.text
    assert "monitors[2]" in resp.json()["error"]["message"]
    assert await monitor_count(world) == 0  # not even the two valid ones


async def test_batch_checks_project_ownership_url_and_role(world):
    foreign = await project(world, who="outsider", org=world["other_org"])
    assert (await batch(world, foreign["id"], [{"type": "dns"}])).status_code == 404
    no_url = await project(world, url=None)
    resp = await batch(world, no_url["id"], [{"type": "dns"}])
    assert (resp.status_code, resp.json()["error"]["code"]) == (422, "project_url_required")
    p = await project(world)
    assert (await batch(world, p["id"], [{"type": "dns"}], who="viewer")).status_code == 403
    assert await monitor_count(world) == 0


async def test_api_keys_need_monitors_write(world):
    p = await project(world)

    async def key(scopes):
        resp = await world["client"].post(
            "/v1/api-keys", json={"organization_id": world["org_id"], "name": f"k-{secrets.token_hex(3)}", "scopes": scopes},
            headers=bearer(world["owner"]),
        )
        return {"Authorization": f"Bearer {resp.json()['data']['key']}"}

    assert (await batch(world, p["id"], [{"type": "dns"}], headers=await key(["monitors:read"]))).status_code == 403
    assert (await batch(world, p["id"], [{"type": "dns"}], headers=await key(["monitors:write"]))).status_code == 201


async def test_created_monitors_are_due_immediately(world):
    p = await project(world)
    resp = await batch(world, p["id"], [{"type": "dns"}])
    async with world["sessions"]() as s:
        m = await s.get(Monitor, UUID(resp.json()["data"][0]["id"]))
        assert (m.is_active, m.current_status) == (True, "pending")


async def test_deleting_a_project_deletes_its_monitors(world):
    p = await project(world)
    other = await project(world)
    await batch(world, p["id"], [{"type": "https"}, {"type": "dns"}])
    await batch(world, other["id"], [{"type": "dns"}])
    assert await monitor_count(world) == 3
    resp = await world["client"].delete(f"/v1/projects/{p['id']}", headers=bearer(world["owner"]))
    assert resp.status_code == 204
    assert await monitor_count(world) == 1


@pytest.mark.parametrize(
    ("host", "target"),
    [
        ("8.8.8.8", "8.8.8.8:5432"),
        ("db.internal", "db.internal:5432"),
        ("2606:4700:4700::1111", "[2606:4700:4700::1111]:5432"),
    ],
)
async def test_a_tcp_monitor_can_use_an_ip_address(world, host, target):
    p = await project(world)
    resp = await create_one(world, {"project_id": p["id"], "name": "DB", "type": "tcp", "port": 5432, "host": host})
    assert resp.status_code == 201, resp.text
    assert resp.json()["data"]["target"] == target


@pytest.mark.parametrize(
    "body",
    [
        {"type": "tcp", "port": 5432, "host": "not a host"},
        {"type": "tcp", "host": "10.0.0.5"},
        {"type": "dns", "host": "10.0.0.5"},
    ],
)
async def test_a_bad_host_is_refused(world, body):
    p = await project(world)
    resp = await create_one(world, {"project_id": p["id"], "name": "DB", **body})
    assert resp.status_code == 422


async def test_a_batch_tcp_monitor_can_use_an_ip_address(world):
    p = await project(world)
    resp = await batch(world, p["id"], [{"type": "tcp", "port": 22, "host": "8.8.8.8"}])
    assert resp.json()["data"][0]["target"] == "8.8.8.8:22"


async def test_a_monitor_without_channels_uses_the_organization_email_channel(world):
    from app.notification_channels.models import NotificationChannel

    async with world["sessions"]() as s:
        channel = NotificationChannel(
            organization_id=UUID(world["org_id"]), name="Email", channel_type="email", config_encrypted="x"
        )
        s.add(channel)
        await s.commit()
        channel_id = str(channel.id)
    p = await project(world)
    resp = await create_one(world, {"project_id": p["id"], "name": "Site", "type": "dns"})
    assert resp.json()["data"]["notification_channel_ids"] == [channel_id]
    chosen = await create_one(
        world, {"project_id": p["id"], "name": "Other", "type": "dns", "notification_channel_ids": []}
    )
    assert chosen.json()["data"]["notification_channel_ids"] == []
