"""The scheduler: one round at a time across workers (Redis lock), and its
"last run" metric only moves when this worker really ran a round."""

import asyncio

import pytest
from prometheus_client import REGISTRY

from app.workers import scheduler


class LockRedis:
    """Just enough of Redis for SET NX PX and DELETE."""

    def __init__(self) -> None:
        self.data: dict[str, str] = {}

    async def set(self, key: str, value: str, nx: bool = False, px: int | None = None) -> bool | None:
        if nx and key in self.data:
            return None
        self.data[key] = value
        return True

    async def delete(self, key: str) -> int:
        return 1 if self.data.pop(key, None) is not None else 0


@pytest.fixture
def redis(monkeypatch) -> LockRedis:
    fake = LockRedis()
    monkeypatch.setattr(scheduler, "get_redis_client", lambda: fake)
    return fake


async def test_only_one_worker_holds_the_lock(redis):
    # The second is asked for while the first is still held
    async with scheduler._scheduler_lock() as first, scheduler._scheduler_lock() as second:
        assert (first, second) == (True, False)
    assert scheduler.SCHEDULER_LOCK_KEY not in redis.data  # released afterwards
    async with scheduler._scheduler_lock() as again:
        assert again is True


async def one_round(monkeypatch) -> list[str]:
    """Run run_scheduler() for exactly one round."""
    rounds: list[str] = []

    async def fake_run_due_monitors(*args, **kwargs) -> int:
        rounds.append("ran")
        return 0

    async def stop(_seconds: float) -> None:
        raise asyncio.CancelledError

    monkeypatch.setattr(scheduler, "run_due_monitors", fake_run_due_monitors)
    monkeypatch.setattr(scheduler, "SqlDeliveryStore", lambda engine: None)
    monkeypatch.setattr(scheduler.asyncio, "sleep", stop)
    with pytest.raises(asyncio.CancelledError):
        await scheduler.run_scheduler()
    return rounds


def last_run() -> float:
    return REGISTRY.get_sample_value("scheduler_last_run_timestamp_seconds") or 0.0


async def test_a_round_with_the_lock_runs_and_reports_it(monkeypatch, redis):
    scheduler.SCHEDULER_LAST_RUN.set(0)
    assert await one_round(monkeypatch) == ["ran"]
    assert last_run() > 0
    assert scheduler.SCHEDULER_LOCK_KEY not in redis.data


async def test_without_the_lock_the_round_is_skipped_and_not_reported(monkeypatch, redis):
    redis.data[scheduler.SCHEDULER_LOCK_KEY] = "another worker"
    scheduler.SCHEDULER_LAST_RUN.set(0)
    assert await one_round(monkeypatch) == []
    assert last_run() == 0  # a waiting worker must not claim "the scheduler ran"
    assert redis.data[scheduler.SCHEDULER_LOCK_KEY] == "another worker"  # not stolen
