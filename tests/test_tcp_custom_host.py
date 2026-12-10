"""TCP monitors can check a chosen host (`target` on a batch item), fall back
to the project URL's host, and refuse unsafe or malformed hosts up front."""

from uuid import UUID

import pytest

from app.checks import tcp_check
from app.checks.tcp_check import TCPCheck
from app.models.monitor import Monitor
from app.services.status import build_check
from app.util.config import get_settings
from tests.test_project_monitors import batch, monitor_count, project
from tests.test_status_pages_api import bearer

pytest_plugins = ["tests.test_project_monitors"]  # its `world` fixture


@pytest.fixture(autouse=True)
def private_targets_refused(monkeypatch):
    """As in production, whatever the local .env says."""
    monkeypatch.setenv("MONITOR_ALLOW_PRIVATE_TARGETS", "false")
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


async def tcp(world, **item):
    p = await project(world)
    resp = await batch(world, p["id"], [{"type": "tcp", **item}])
    return p, resp


# --- the chosen host is stored --------------------------------------------------------


@pytest.mark.parametrize(
    ("chosen", "port", "stored"),
    [
        ("db.acme.com", 5432, "db.acme.com:5432"),
        ("  DB.Acme.com ", 5432, "db.acme.com:5432"),
        ("8.8.8.8", 53, "8.8.8.8:53"),
        ("2606:4700:4700::1111", 443, "[2606:4700:4700::1111]:443"),
        ("[2606:4700:4700::1111]", 443, "[2606:4700:4700::1111]:443"),
    ],
)
async def test_a_chosen_host_and_port_are_stored(world, chosen, port, stored):
    p, resp = await tcp(world, target=chosen, port=port)
    assert resp.status_code == 201, resp.text
    data = resp.json()["data"][0]
    assert (data["type"], data["target"]) == ("tcp", stored)  # not the project's shop.acme.com
    assert data["name"] == f"{p['name']} TCP {port}"


@pytest.mark.parametrize("item", [{}, {"target": ""}, {"target": "   "}, {"target": None}])
async def test_without_a_target_the_project_host_is_used(world, item):
    _, resp = await tcp(world, port=5432, **item)
    assert resp.json()["data"][0]["target"] == "shop.acme.com:5432"


async def test_host_still_works_and_may_repeat_target(world):
    _, by_host = await tcp(world, host="db.acme.com", port=5432)
    assert by_host.json()["data"][0]["target"] == "db.acme.com:5432"
    _, both = await tcp(world, host="db.acme.com", target="DB.acme.com", port=5432)
    assert both.json()["data"][0]["target"] == "db.acme.com:5432"


async def test_several_tcp_hosts_in_one_batch(world):
    p = await project(world)
    resp = await batch(world, p["id"], [
        {"type": "tcp", "port": 5432, "target": "db.acme.com"},
        {"type": "tcp", "port": 6379, "target": "cache.acme.com"},
        {"type": "tcp", "port": 443},
    ])
    assert sorted(m["target"] for m in resp.json()["data"]) == [
        "cache.acme.com:6379", "db.acme.com:5432", "shop.acme.com:443",
    ]


async def test_other_types_still_follow_the_project_url(world):
    p = await project(world)
    resp = await batch(world, p["id"], [
        {"type": "https", "target": "https://elsewhere.example"},
        {"type": "dns", "target": "elsewhere.example"},
        {"type": "sdk", "target": "anything"},
    ])
    assert resp.status_code == 201, resp.text
    made = {m["type"]: m for m in resp.json()["data"]}
    assert made["https"]["target"] == "https://shop.acme.com/health?x=1"
    assert made["dns"]["target"] == "shop.acme.com"
    assert made["push"]["push_token"]


# --- refused, and nothing is created ---------------------------------------------------


@pytest.mark.parametrize(
    "item",
    [
        {"target": "bad host", "port": 5432},
        {"target": "db_acme!.com", "port": 5432},
        {"target": "db.acme.com:5432", "port": 5432},  # the port goes in "port"
        {"target": "db.acme.com"},  # no port
        {"target": "db.acme.com", "port": 0},
        {"target": "db.acme.com", "port": 70000},
        {"target": "db.acme.com", "host": "other.acme.com", "port": 5432},
    ],
)
async def test_malformed_hosts_and_ports_are_refused(world, item):
    _, resp = await tcp(world, **item)
    assert resp.status_code == 422, resp.text
    assert await monitor_count(world) == 0


@pytest.mark.parametrize(
    "host",
    ["localhost", "api.localhost", "127.0.0.1", "10.0.0.5", "172.16.3.4", "192.168.1.1",
     "169.254.169.254", "100.64.0.1", "0.0.0.0", "::1", "fe80::1", "fd00::1", "::ffff:127.0.0.1"],
)
async def test_unsafe_hosts_are_refused(world, host):
    p = await project(world)
    resp = await batch(world, p["id"], [{"type": "dns"}, {"type": "tcp", "target": host, "port": 6379}])
    assert resp.status_code == 422, resp.text
    assert resp.json()["error"]["message"].startswith("monitors[1]: TCP monitors can't check")
    assert await monitor_count(world) == 0  # the valid dns monitor is rolled back too


async def test_a_project_url_on_a_private_address_is_refused_for_tcp(world):
    p = await project(world, url="http://192.168.1.10/")
    resp = await batch(world, p["id"], [{"type": "tcp", "port": 22}])
    assert resp.status_code == 422


async def test_development_can_allow_private_hosts(world, monkeypatch):
    monkeypatch.setenv("MONITOR_ALLOW_PRIVATE_TARGETS", "true")
    get_settings.cache_clear()
    _, resp = await tcp(world, target="localhost", port=6379)
    assert resp.json()["data"][0]["target"] == "localhost:6379"


# --- editing a target follows the same rules -------------------------------------------


async def test_editing_a_tcp_target_is_validated(world):
    _, resp = await tcp(world, target="db.acme.com", port=5432)
    path = f"/v1/monitors/{resp.json()['data'][0]['id']}"
    headers = bearer(world["owner"])
    for bad in ("not-a-host-port", "db.acme.com:99999", "bad host:22", "127.0.0.1:6379", "localhost:22"):
        refused = await world["client"].patch(path, json={"target": bad}, headers=headers)
        assert refused.status_code == 422, bad
    moved = await world["client"].patch(path, json={"target": "replica.acme.com:5433"}, headers=headers)
    assert moved.status_code == 200, moved.text
    assert moved.json()["data"]["target"] == "replica.acme.com:5433"


# --- the runner checks the stored host and port ----------------------------------------


async def test_the_check_connects_to_the_stored_host_and_port(world, monkeypatch):
    _, resp = await tcp(world, target="db.acme.com", port=5432)
    async with world["sessions"]() as s:
        monitor = await s.get(Monitor, UUID(resp.json()["data"][0]["id"]))
    check = build_check(monitor)
    assert isinstance(check, TCPCheck)
    assert (check.host, check.port) == ("db.acme.com", 5432)

    looked_up, connected = [], []

    async def resolver(host, port):
        looked_up.append((host, port))
        return ["93.184.216.34"]

    class Writer:
        def close(self):
            pass

        async def wait_closed(self):
            pass

    async def open_connection(host, port):
        connected.append((host, port))
        return None, Writer()

    monkeypatch.setattr(tcp_check, "system_resolver", resolver)
    monkeypatch.setattr(tcp_check.asyncio, "open_connection", open_connection)
    result = await build_check(monitor).run()
    assert result.status == "up"
    assert looked_up == [("db.acme.com", 5432)]
    assert connected == [("93.184.216.34", 5432)]  # the checked address, not a second lookup
