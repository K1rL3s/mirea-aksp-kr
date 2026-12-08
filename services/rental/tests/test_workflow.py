import asyncio
from datetime import UTC, datetime, timedelta
from uuid import UUID

import pytest
from redis.exceptions import RedisError
from rental.adapters import RedisBookingExpiry
from rental.domain import ApiError, Attempt, Operation, Reply
from rental.workflow import RentalWorkflow


def test_booking_replay_does_not_repeat_the_expiry_schedule():
    store = MemoryStore()
    expiry = MemoryExpiry()
    workflow = RentalWorkflow(store, MemoryUpstreams(), MemoryBroker(), expiry, run)
    operation = make_operation()
    car_id = UUID(int=2)

    async def scenario():
        first = await workflow.book(operation, car_id, "verified")
        second = await workflow.book(operation, car_id, "verified")
        return first, second

    first, second = asyncio.run(scenario())
    assert (
        first
        == second
        == Reply(
            201, {"booking_id": str(UUID(int=3)), "expires_at": "2030-01-01T00:10:00Z"}
        )
    )
    assert expiry.scheduled == [(str(UUID(int=3)), "2030-01-01T00:10:00Z")]


def test_start_uses_confirmation_to_complete_the_prepared_attempt():
    store = MemoryStore()
    broker = MemoryBroker()
    workflow = RentalWorkflow(store, MemoryUpstreams(), broker, MemoryExpiry(), run)
    operation = make_operation()
    result = asyncio.run(workflow.start(operation, UUID(int=3), datetime.now(UTC)))
    assert result == Reply(201, {"status": "driving"})
    assert store.confirmation == {"command_id": "command-1", "status": "ok"}
    assert broker.command_id == "command-1"


def make_operation():
    return Operation(UUID(int=1), "/bookings", UUID(int=4), UUID(int=5), {})


async def run(function, *args):
    return function(*args)


class MemoryStore:
    def __init__(self):
        self.reply = None
        self.confirmation = None

    def replay(self, operation):
        return self.reply

    def book(self, operation, car_id, terms):
        self.reply = Reply(
            201, {"booking_id": str(UUID(int=3)), "expires_at": "2030-01-01T00:10:00Z"}
        )
        return self.reply, True

    def prepare_start(self, operation, booking_id, deadline):
        return Attempt(
            {"command_id": "command-1", "request_id": str(operation.request_id)},
            deadline,
        )

    def complete_start(self, operation, booking_id, confirmation):
        self.confirmation = confirmation
        return Reply(201, {"status": "driving"})

    def prepare_finish(self, operation, trip_id, zone_id=None, deadline=None):
        if zone_id is None:
            return UUID(int=2)
        self.zone_id = zone_id
        return Attempt(
            {"command_id": "command-1", "request_id": str(operation.request_id)},
            deadline,
        )

    def complete_finish(self, operation, trip_id, confirmation):
        self.confirmation = confirmation
        return Reply(200, {"status": "finished", "total_kopecks": 50010})


class MemoryUpstreams:
    async def terms(self, car_id, request_id):
        return {"enabled": True}

    async def finish_zone(self, car_id, request_id):
        return UUID(int=6)


class MemoryBroker:
    def __init__(self):
        self.command_id = None

    async def confirm(self, attempt):
        self.command_id = attempt.command["command_id"]
        return {"command_id": self.command_id, "status": "ok"}


class MemoryExpiry:
    def __init__(self):
        self.scheduled = []

    async def schedule(self, booking_id, expires_at):
        self.scheduled.append((booking_id, expires_at))


def test_finish_checks_zone_before_completing_the_command():
    store = MemoryStore()
    workflow = RentalWorkflow(
        store, MemoryUpstreams(), MemoryBroker(), MemoryExpiry(), run
    )
    result = asyncio.run(workflow.finish(make_operation(), UUID(int=7)))
    assert result == Reply(200, {"status": "finished", "total_kopecks": 50010})
    assert store.zone_id == UUID(int=6)
    assert store.confirmation == {"command_id": "command-1", "status": "ok"}


def test_redis_expiry_sets_remaining_ttl_and_ignores_unavailability():
    redis = MemoryRedis()
    expiry = RedisBookingExpiry(redis)
    expires = (datetime.now(UTC) + timedelta(seconds=10)).isoformat()

    async def scenario():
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
    def __init__(self):
        self.keys = []
        self.unavailable = False

    async def set(self, key, value, *, px):
        if self.unavailable:
            raise RedisError("unavailable")
        self.keys.append((key, value, px))


def test_start_timeout_does_not_complete_without_vehicle_confirmation():
    store = MemoryStore()
    workflow = RentalWorkflow(
        store, MemoryUpstreams(), TimeoutBroker(), MemoryExpiry(), run
    )
    with pytest.raises(ApiError) as error:
        asyncio.run(workflow.start(make_operation(), UUID(int=3), datetime.now(UTC)))
    assert error.value.code == "vehicle_timeout"
    assert store.confirmation is None


class TimeoutBroker:
    async def confirm(self, attempt):
        raise ApiError("vehicle_timeout")
