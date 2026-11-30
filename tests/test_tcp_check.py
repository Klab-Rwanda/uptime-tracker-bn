import asyncio
from typing import Any

import pytest

from app.checks.tcp_check import TCPCheck


def make_check(host: str = "example.com", port: int = 443, timeout_seconds: int = 5) -> TCPCheck:
    return TCPCheck(monitor_id="m1", host=host, port=port, timeout_seconds=timeout_seconds)


class FakeWriter:
    def close(self) -> None:
        pass

    async def wait_closed(self) -> None:
        pass


def fake_open_ok() -> Any:
    async def _open(host: str, port: int) -> tuple[asyncio.StreamReader, FakeWriter]:
        return asyncio.StreamReader(), FakeWriter()

    return _open


async def test_up_when_connection_succeeds(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("asyncio.open_connection", fake_open_ok())
    result = await make_check().run()
    assert result.status == "up"
    assert result.error_message is None
    assert result.checked_at.tzinfo is not None


async def test_down_on_connection_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    async def fake_open(host: str, port: int) -> None:
        raise OSError("Connection refused")

    monkeypatch.setattr("asyncio.open_connection", fake_open)
    result = await make_check().run()
    assert result.status == "down"
    assert result.error_message == "Connection failed (OSError)"
    assert "Connection refused" not in (result.error_message or "")


async def test_down_on_timeout(monkeypatch: pytest.MonkeyPatch) -> None:
    async def fake_open(host: str, port: int) -> None:
        raise TimeoutError

    monkeypatch.setattr("asyncio.open_connection", fake_open)
    result = await make_check(timeout_seconds=3).run()
    assert result.status == "down"
    assert result.error_message == "Connection timed out after 3s"


async def test_response_time_is_recorded(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("asyncio.open_connection", fake_open_ok())
    result = await make_check().run()
    assert result.response_time_ms >= 0


async def test_host_and_port_are_passed_correctly(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: dict[str, object] = {}

    async def fake_open(host: str, port: int) -> tuple[asyncio.StreamReader, FakeWriter]:
        calls["host"] = host
        calls["port"] = port
        return asyncio.StreamReader(), FakeWriter()

    monkeypatch.setattr("asyncio.open_connection", fake_open)
    await TCPCheck(monitor_id="m", host="db.acme.com", port=5432).run()
    assert calls["host"] == "db.acme.com"
    assert calls["port"] == 5432
