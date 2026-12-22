import asyncio
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID

import pytest
from redis.exceptions import RedisError

from rental.adapters import RedisBookingExpiry
from rental.domain import ApiError, Attempt, Operation, Reply
from rental.workflow import RentalWorkflow


def test_booking_replay_does_not_repeat_the_expiry_schedule() -> None:
    store = MemoryStore()
    expiry = MemoryExpiry()
    workflow = RentalWorkflow(store, MemoryUpstreams(), MemoryBroker(), expiry, run)
    operation = make_operation()
    car_id = UUID(int=2)

    async def scenario() -> tuple[Reply, Reply]:
        first = await workflow.book(operation, car_id, "verified")
        second = await workflow.book(operation, car_id, "verified")
        return first, second

    first, second = asyncio.run(scenario())
    assert (
        first
        == second
        == Reply(
            201,
            {"booking_id": str(UUID(int=3)), "expires_at": "2030-01-01T00:10:00Z"},
        )
    )
    assert expiry.scheduled == [(str(UUID(int=3)), "2030-01-01T00:10:00Z")]


def test_start_uses_confirmation_to_complete_the_prepared_attempt() -> None:
    store = MemoryStore()
    broker = MemoryBroker()
    workflow = RentalWorkflow(store, MemoryUpstreams(), broker, MemoryExpiry(), run)
    operation = make_operation()
    result = asyncio.run(workflow.start(operation, UUID(int=3), datetime.now(UTC)))
    assert result == Reply(201, {"status": "driving"})
    assert store.confirmation == {"command_id": "command-1", "status": "ok"}
    assert broker.command_id == "command-1"


def make_operation() -> Operation:
    return Operation(UUID(int=1), "/bookings", UUID(int=4), UUID(int=5), {})


async def run[Result, **P](
    func: Callable[P, Result],
    *args: P.args,
    **kwargs: P.kwargs,
) -> Result:
    return func(*args, **kwargs)


class MemoryStore:
    def __init__(self) -> None:
        self.reply: Reply | None = None
        self.confirmation: dict[str, Any] | None = None

    def replay(self, _operation: Operation) -> Reply | None:
        return self.reply

    def book(
        self,
        _operation: Operation,
        _car_id: UUID,
        _terms: dict[str, Any] | None,
    ) -> tuple[Reply, bool]:
        self.reply = Reply(
            201,
            {"booking_id": str(UUID(int=3)), "expires_at": "2030-01-01T00:10:00Z"},
        )
        return self.reply, True

    def prepare_start(
        self,
        operation: Operation,
        _booking_id: UUID,
        deadline: datetime,
    ) -> Attempt:
        return Attempt(
            {"command_id": "command-1", "request_id": str(operation.request_id)},
            deadline,
        )

    def complete_start(
        self,
        _operation: Operation,
        _booking_id: UUID,
        confirmation: dict[str, Any],
    ) -> Reply:
        self.confirmation = confirmation
        return Reply(201, {"status": "driving"})

    def prepare_finish(
        self,
        operation: Operation,
        _trip_id: UUID,
        zone_id: UUID | None = None,
        deadline: datetime | None = None,
    ) -> Attempt | UUID:
        if zone_id is None:
            return UUID(int=2)
        assert deadline is not None
        self.zone_id = zone_id
        return Attempt(
            {"command_id": "command-1", "request_id": str(operation.request_id)},
            deadline,
        )

    def complete_finish(
        self,
        _operation: Operation,
        _trip_id: UUID,
        confirmation: dict[str, Any],
    ) -> Reply:
        self.confirmation = confirmation
        return Reply(200, {"status": "finished", "total_kopecks": 49635})


class MemoryUpstreams:
    async def terms(self, _car_id: UUID, _request_id: UUID) -> dict[str, Any]:
        return {"enabled": True}

    async def finish_zone(self, _car_id: UUID, _request_id: UUID) -> UUID:
        return UUID(int=6)


class MemoryBroker:
    def __init__(self) -> None:
        self.command_id: str | None = None

    async def confirm(self, attempt: Attempt) -> dict[str, Any]:
        self.command_id = attempt.command["command_id"]
        return {"command_id": self.command_id, "status": "ok"}


class MemoryExpiry:
    def __init__(self) -> None:
        self.scheduled: list[tuple[str, str]] = []

    async def schedule(self, booking_id: str, expires_at: str) -> None:
        self.scheduled.append((booking_id, expires_at))


def test_finish_checks_zone_before_completing_the_command() -> None:
    store = MemoryStore()
    workflow = RentalWorkflow(
        store,
        MemoryUpstreams(),
        MemoryBroker(),
        MemoryExpiry(),
        run,
    )
    result = asyncio.run(workflow.finish(make_operation(), UUID(int=7)))
    assert result == Reply(200, {"status": "finished", "total_kopecks": 49635})
    assert store.zone_id == UUID(int=6)
    assert store.confirmation == {"command_id": "command-1", "status": "ok"}


def test_redis_expiry_sets_remaining_ttl_and_ignores_unavailability() -> None:
    redis = MemoryRedis()
    expiry = RedisBookingExpiry(redis)
    expires = (datetime.now(UTC) + timedelta(seconds=10)).isoformat()

    async def scenario() -> None:
        await expiry.schedule("booking-1", expires)
        redis.unavailable = True
        await expiry.schedule("booking-2", expires)
        await expiry.schedule("expired", "2020-01-01T00:00:00Z")

    asyncio.run(scenario())
    assert len(redis.keys) == 1
    key, value, ttl = redis.keys[0]
    assert (key, value) == ("rental:booking:booking-1", "1")
    assert 0 < ttl <= 10000


class MemoryRedis:
    def __init__(self) -> None:
        self.keys: list[tuple[str, str, int]] = []
        self.unavailable = False

    async def set(self, key: str, value: str, *, px: int) -> None:
        if self.unavailable:
            raise RedisError("unavailable")
        self.keys.append((key, value, px))


def test_start_timeout_does_not_complete_without_vehicle_confirmation() -> None:
    store = MemoryStore()
    workflow = RentalWorkflow(
        store,
        MemoryUpstreams(),
        TimeoutBroker(),
        MemoryExpiry(),
        run,
    )
    with pytest.raises(ApiError) as error:
        asyncio.run(workflow.start(make_operation(), UUID(int=3), datetime.now(UTC)))
    assert error.value.code == "vehicle_timeout"
    assert store.confirmation is None


class TimeoutBroker:
    async def confirm(self, _attempt: Attempt) -> dict[str, Any]:
        raise ApiError("vehicle_timeout")
