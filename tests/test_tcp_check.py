import asyncio
import pytest

import pytest

from app.checks.tcp_check import TCPCheck


async def public_dns(host, port):
    """Fake DNS: every name is a public address, so no test touches the network."""
    return ["93.184.216.34"]


def make_check(host="example.com", port=443, timeout_seconds=5, resolver=public_dns, **kwargs):
    return TCPCheck(
        monitor_id="m1", host=host, port=port, timeout_seconds=timeout_seconds, resolver=resolver, **kwargs
    )


# --- helpers ------------------------------------------------------------------


def open_connection_ok(host, port):
    """Simulates a successful TCP handshake."""
    reader = asyncio.StreamReader()
    protocol = asyncio.StreamReaderProtocol(reader)
    writer = asyncio.StreamWriter(None, protocol, reader, asyncio.get_event_loop())  # type: ignore[arg-type]
    future: asyncio.Future = asyncio.get_event_loop().create_future()
    future.set_result((reader, writer))
    return future


# --- results ------------------------------------------------------------------


async def test_up_when_connection_succeeds(monkeypatch):
    async def fake_open(host, port):
        reader = asyncio.StreamReader()
        # A minimal writer-like object is enough; we only call close/wait_closed
        class FakeWriter:
            def close(self): pass
            async def wait_closed(self): pass

        return reader, FakeWriter()

    monkeypatch.setattr("asyncio.open_connection", fake_open)
    result = await make_check().run()
    assert result.status == "up"
    assert result.error_message is None
    assert result.checked_at.tzinfo is not None


async def test_down_on_connection_refused(monkeypatch):
    async def fake_open(host, port):
        raise OSError("Connection refused")

    monkeypatch.setattr("asyncio.open_connection", fake_open)
    result = await make_check().run()
    assert result.status == "down"
    assert result.error_message == "Connection failed (OSError)"
    # Raw OS message must not leak (could contain internal IPs)
    assert "Connection refused" not in result.error_message


async def test_down_on_timeout(monkeypatch):
    async def fake_open(host, port):
        raise TimeoutError

    monkeypatch.setattr("asyncio.open_connection", fake_open)
    result = await make_check(timeout_seconds=3).run()
    assert result.status == "down"
    assert result.error_message == "Connection timed out after 3s"


async def test_response_time_is_recorded(monkeypatch):
    async def fake_open(host, port):
        class FakeWriter:
            def close(self): pass
            async def wait_closed(self): pass

        return asyncio.StreamReader(), FakeWriter()

    monkeypatch.setattr("asyncio.open_connection", fake_open)
    result = await make_check().run()
    assert result.response_time_ms >= 0


async def test_host_and_port_are_passed_correctly(monkeypatch):
    calls = {}

    async def fake_open(host, port):
        calls["host"] = host
        calls["port"] = port

        class FakeWriter:
            def close(self): pass
            async def wait_closed(self): pass

        return asyncio.StreamReader(), FakeWriter()

    async def resolve(host, port):
        calls["resolved"] = (host, port)
        return ["93.184.216.34"]

    monkeypatch.setattr("asyncio.open_connection", fake_open)
    await TCPCheck(monitor_id="m", host="db.acme.com", port=5432, resolver=resolve).run()
    assert calls["resolved"] == ("db.acme.com", 5432)
    assert (calls["host"], calls["port"]) == ("93.184.216.34", 5432)  # the checked IP


# --- private networks -------------------------------------------------------------


def dns_answering(*ips):
    async def resolver(host, port):
        return list(ips)

    return resolver


async def never_connect(monkeypatch):
    async def fake_open(host, port):
        raise AssertionError("must not connect")

    monkeypatch.setattr("asyncio.open_connection", fake_open)



@pytest.mark.parametrize(
    "ips",
    [["127.0.0.1"], ["10.0.0.5"], ["192.168.1.10"], ["169.254.169.254"], ["::1"], ["93.184.216.34", "10.0.0.5"]],
)
async def test_private_addresses_are_refused_without_connecting(monkeypatch, ips):
    await never_connect(monkeypatch)
    result = await make_check(host="internal.example", resolver=dns_answering(*ips)).run()
    assert (result.status, result.error_message) == ("down", "Host resolves to a non-public address")


async def test_private_addresses_allowed_in_development(monkeypatch):
    seen = []

    async def fake_open(host, port):
        seen.append((host, port))

        class FakeWriter:
            def close(self): pass
            async def wait_closed(self): pass

        return asyncio.StreamReader(), FakeWriter()

    monkeypatch.setattr("asyncio.open_connection", fake_open)
    result = await make_check(host="localhost", port=6379, resolver=dns_answering("127.0.0.1"), allow_private=True).run()
    assert result.status == "up"
    assert seen == [("127.0.0.1", 6379)]


async def test_connects_to_the_checked_ip_not_the_name(monkeypatch):
    seen = []

    async def fake_open(host, port):
        seen.append(host)

        class FakeWriter:
            def close(self): pass
            async def wait_closed(self): pass

        return asyncio.StreamReader(), FakeWriter()

    monkeypatch.setattr("asyncio.open_connection", fake_open)
    await make_check(resolver=dns_answering("93.184.216.34")).run()
    assert seen == ["93.184.216.34"]  # a second DNS answer can't swap in a private IP


async def test_unresolvable_host_is_down(monkeypatch):
    async def failing(host, port):
        raise OSError("no such host")

    await never_connect(monkeypatch)
    result = await make_check(resolver=failing).run()
    assert (result.status, result.error_message) == ("down", "Could not resolve the host")


async def test_bracketed_ipv6_and_bad_ports(monkeypatch):
    await never_connect(monkeypatch)
    assert make_check(host="[2001:db8::1]").host == "2001:db8::1"
    result = await make_check(port=70000).run()
    assert (result.status, result.error_message) == ("down", "Invalid host or port")
