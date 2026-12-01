import asyncio
import time
from datetime import UTC, datetime

from app.checks.base import BaseCheck
from app.checks.result import CheckResult
from app.services.webhook.url_safety import Resolver, is_public_ip, system_resolver


class TCPCheck(BaseCheck):
    """Does host:port accept a TCP connection?

    The host is resolved first and every address must be public, unless
    allow_private (MONITOR_ALLOW_PRIVATE_TARGETS, development only). Otherwise
    any customer could use our servers to map our own private network
    (localhost:6379, postgres:5432, 10.0.0.5:22...). We then connect to the
    checked IP itself, so a second DNS answer can't swap in a private one.
    """

    def __init__(
        self,
        monitor_id: str,
        host: str,
        port: int,
        timeout_seconds: int = 10,
        *,
        allow_private: bool = False,
        resolver: Resolver | None = None,
    ):
        self.monitor_id = monitor_id
        self.host = host.strip().strip("[]")  # "[::1]" -> "::1"
        self.port = port
        self.timeout_seconds = timeout_seconds
        self._allow_private = allow_private
        self._resolver = resolver or system_resolver

    def _result(
        self, status: str, checked_at: datetime, start: float, error: str | None = None
    ) -> CheckResult:
        return CheckResult(
            monitor_id=self.monitor_id,
            status=status,
            response_time_ms=int((time.monotonic() - start) * 1000),
            checked_at=checked_at,
            error_message=error,
        )

    async def _safe_ip(self) -> str:
        """The address to connect to; raises ValueError if it isn't allowed."""
        ips = await self._resolver(self.host, self.port)
        if not ips:
            raise ValueError("Host did not resolve to an address")
        if not self._allow_private and not all(is_public_ip(ip) for ip in ips):
            raise ValueError("Host resolves to a non-public address")
        return ips[0]

    async def run(self) -> CheckResult:
        checked_at = datetime.now(UTC)
        start = time.monotonic()
        if not (1 <= self.port <= 65535) or not self.host:
            return self._result("down", checked_at, start, "Invalid host or port")
        try:
            ip = await self._safe_ip()
        except ValueError as exc:
            return self._result("down", checked_at, start, str(exc))
        except (OSError, TimeoutError):
            return self._result("down", checked_at, start, "Could not resolve the host")
        try:
            _, writer = await asyncio.wait_for(
                asyncio.open_connection(ip, self.port),
                timeout=self.timeout_seconds,
            )
            writer.close()
            await writer.wait_closed()
        except TimeoutError:
            return self._result(
                "down", checked_at, start,
                f"Connection timed out after {self.timeout_seconds}s",
            )
        except OSError as exc:
            # OSError covers connection refused, host unreachable, etc.
            # We only report the error type, not the message, because the
            # message can contain internal IPs or hostnames.
            return self._result(
                "down", checked_at, start,
                f"Connection failed ({type(exc).__name__})",
            )
        return self._result("up", checked_at, start)
