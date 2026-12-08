import asyncio
import json
import os
import time
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock
from uuid import uuid4

import httpx
import nats
import pytest
from test_auth_gateway import driver as driver
from test_auth_gateway import edge as edge
from test_auth_gateway import error
from test_auth_gateway import operator as operator
from test_fleet import fleet_db as fleet_db
from test_infrastructure import broker_connect
from test_rental import (
    CAR,
    CENTER,
    backdate,
    cancel,
    make_booking,
    poll,
    post,
    verified_driver,
)
from test_rental import rental_db as rental_db

from services.iot.iot import simulator
from services.iot.iot.store import RedisTelematics
from services.telematics import Telemetry

RAW = "iot.v1.telemetry.raw"
LATEST = "iot.v1.telemetry.latest"
COMMANDS = "iot.v1.commands"
CAR_WITHOUT_DEVICE = "00000000-0000-4000-8000-000000000204"


def test_live_simulator_confirms_opening_and_closing_and_updates_map(
    edge, driver, operator, fleet_db
):
    _, unverified = driver
    route = f"/operator/cars/{CAR}/telemetry"
    error(edge.get(route, headers=unverified), 403, "forbidden")

    def latest():
        response = edge.get(route, headers=operator)
        if response.status_code != 404:
            return response.raise_for_status().json()
        return None

    initial = asyncio.run(eventually(latest))
    assert initial["doors_locked"] and not initial["ignition_on"]
    assert car_is_visible(edge, unverified)

    client = verified_driver(edge, operator)
    booking = make_booking(edge, client)
    poll(lambda: not car_is_visible(edge, client))
    started = time.monotonic()
    trip = post(edge, f"/bookings/{booking['booking_id']}/start", client)
    assert trip.status_code == 201, trip.text
    assert time.monotonic() - started < 3

    def moved():
        telemetry = latest()
        if (
            telemetry
            and telemetry["ignition_on"]
            and telemetry["position"] != initial["position"]
        ):
            return telemetry
        return None

    captured = asyncio.run(eventually(moved))
    assert not captured["doors_locked"]
    assert captured["fuel_pct"] < initial["fuel_pct"]
    poll(
        lambda: fleet_db.execute(
            "SELECT position_observed_at >= %s FROM cars WHERE car_id = %s",
            (captured["observed_at"], CAR),
        ).fetchone()[0]
    )
    lat, lon = fleet_db.execute(
        "SELECT ST_Y(position::geometry), ST_X(position::geometry) FROM cars WHERE car_id = %s",
        (CAR,),
    ).fetchone()
    assert {"lat": lat, "lon": lon} != CENTER
    assert not car_is_visible(edge, client)

    finished = post(edge, f"/trips/{trip.json()['trip_id']}/finish", client)
    assert finished.raise_for_status().json()["status"] == "finished"
    poll(lambda: car_is_visible(edge, client))

    def stopped():
        telemetry = latest()
        return telemetry and telemetry["doors_locked"] and not telemetry["ignition_on"]

    poll(stopped)


def test_cancellation_and_expiry_release_fleet_availability(edge, operator, rental_db):
    client = verified_driver(edge, operator)
    booking = make_booking(edge, client)
    poll(lambda: not car_is_visible(edge, client))
    cancel(edge, client, booking)
    poll(lambda: car_is_visible(edge, client))

    booking = make_booking(edge, client)
    poll(lambda: not car_is_visible(edge, client))
    backdate(rental_db, booking["booking_id"])
    poll(lambda: car_is_visible(edge, client))


def test_fleet_acks_only_committed_events_and_ignores_duplicate_and_older_versions(
    fleet_db,
    projection_car,
):
    car_id = projection_car
    fleet_db.execute(
        "ALTER TABLE cars ADD CONSTRAINT reject_occupied CHECK (NOT occupied) NOT VALID"
    )

    async def exercise():
        async with await broker_connect() as broker:
            js = broker.jetstream(timeout=2)
            current = occupancy(car_id, 3, occupied=True)
            try:
                info = await js.consumer_info("RENTAL_EVENTS", "fleet-v1")
                assert info.config.durable_name == "fleet-v1"
                assert info.config.ack_policy == "explicit"
                publication = await js.publish(
                    "rental.v1.booking.created", encode(current)
                )
                await wait_for_redelivery(js, publication.seq)
                assert projection(fleet_db, car_id) == (False, 0)
                assert not event_processed(fleet_db, current)
            finally:
                fleet_db.execute("ALTER TABLE cars DROP CONSTRAINT reject_occupied")

            await eventually(lambda: projection(fleet_db, car_id) == (True, 3))
            duplicate = current | {"data": current["data"] | {"car_version": 4}}
            stale = occupancy(car_id, 2, occupied=False)
            await js.publish("rental.v1.booking.created", encode(duplicate))
            await js.publish("rental.v1.booking.cancelled", encode(stale))
            trip_mode = occupancy(car_id, 5, occupied=False)
            trip_mode["data"] = {
                "booking_id": trip_mode["data"]["booking_id"],
                "car_id": car_id,
                "trip_id": str(uuid4()),
                "mode": "waiting",
            }
            await js.publish("rental.v1.trip.mode_changed", encode(trip_mode))
            await eventually(lambda: event_processed(fleet_db, trip_mode))
            assert event_processed(fleet_db, stale)
            assert projection(fleet_db, car_id) == (True, 3)
            released = occupancy(car_id, 4, occupied=False)
            await js.publish("rental.v1.booking.cancelled", encode(released))
            await eventually(lambda: projection(fleet_db, car_id) == (False, 4))

    asyncio.run(exercise())


def test_telemetry_guards_timestamps_and_distinguishes_operator_and_rental(
    edge, operator, fleet_db, projection_car
):
    car_id = projection_car
    route = f"/operator/cars/{car_id}/telemetry"
    internal = f"/internal/v1/cars/{car_id}/telemetry"
    rental_token = {"Authorization": f"Bearer {os.environ['RENTAL_IOT_TOKEN']}"}
    gateway_token = {"Authorization": f"Bearer {os.environ['AUTH_GW_IOT_TOKEN']}"}

    async def exercise():
        async with await broker_connect() as broker:
            latest = await broker.subscribe(LATEST)
            await broker.flush()
            old = sample(car_id, datetime.now(UTC) - timedelta(seconds=20))
            await broker.publish(RAW, encode(old))
            assert await next_telemetry(latest, car_id) == old
            assert edge.get(route, headers=operator).raise_for_status().json() == old
            with httpx.Client(base_url="http://iot:8000", timeout=2) as iot:
                error(iot.get(internal, headers=gateway_token), 403, "forbidden")
                error(iot.get(route, headers=rental_token), 403, "forbidden")
                error(
                    iot.get(internal, headers=rental_token),
                    404,
                    "telemetry_unavailable",
                )

                recent_at = datetime.now(UTC)
                recent = sample(car_id, recent_at, {"lat": 55.76, "lon": 37.65})
                await broker.publish(RAW, encode(recent))
                assert await next_telemetry(latest, car_id) == recent
                assert (
                    iot.get(internal, headers=rental_token).raise_for_status().json()
                    == recent
                )

                repeated = sample(car_id, recent_at)
                older = sample(car_id, recent_at - timedelta(microseconds=1))
                future = sample(car_id, recent_at + timedelta(seconds=30))
                for rejected in (repeated, older, future):
                    await broker.publish(RAW, encode(rejected))
                with pytest.raises(TimeoutError):
                    await next_telemetry(latest, car_id, timeout=0.3)
                assert (
                    edge.get(route, headers=operator).raise_for_status().json()
                    == recent
                )
                await eventually(
                    lambda: (
                        projected_position(fleet_db, car_id)
                        == (*recent["position"].values(), recent_at)
                    )
                )
                for ignored in (repeated, older, future):
                    await broker.publish(LATEST, encode(ignored))
                await broker.flush()
                await asyncio.sleep(0.2)
                assert projected_position(fleet_db, car_id) == (
                    *recent["position"].values(),
                    recent_at,
                )
                metrics = iot.get("/metrics").raise_for_status().text
                assert "iot_telemetry_accepted_total" in metrics

    asyncio.run(exercise())


def test_no_device_returns_vehicle_timeout(edge, operator):
    client = verified_driver(edge, operator)
    booking = (
        post(edge, "/bookings", client, {"car_id": CAR_WITHOUT_DEVICE})
        .raise_for_status()
        .json()
    )
    started = time.monotonic()
    result = post(edge, f"/bookings/{booking['booking_id']}/start", client)
    error(result, 504, "vehicle_timeout")
    assert 2.5 < time.monotonic() - started < 4
    cancel(edge, client, booking)


def test_device_replays_commands_and_respects_both_deadlines():
    async def exercise():
        async with await broker_connect() as broker:
            topic = f"iot.v1.device.{CAR}.commands"
            unlock = command(CAR, "unlock")
            lock = command(CAR, "lock")
            original = await request_command(broker, COMMANDS, unlock)
            assert original["result"] == "ok"
            assert (await request_command(broker, COMMANDS, lock))["result"] == "ok"
            assert await request_command(broker, COMMANDS, unlock) == original
            assert (
                await request_command(
                    broker, topic, unlock, datetime.now(UTC) - timedelta(seconds=1)
                )
                == original
            )
            for collision in (
                unlock | {"action": "lock"},
                unlock | {"car_id": CAR_WITHOUT_DEVICE},
            ):
                for subject in (COMMANDS, topic):
                    assert (await request_command(broker, subject, collision))[
                        "reason"
                    ] == "device_rejected"

            wait_over = command(CAR, "unlock")
            with pytest.raises(nats.errors.TimeoutError):
                await request_command(
                    broker,
                    topic,
                    wait_over,
                    datetime.now(UTC) - timedelta(seconds=1),
                    timeout=0.2,
                )
            expired = command(
                CAR, "unlock", valid_until=datetime.now(UTC) - timedelta(seconds=1)
            )
            rejection = await request_command(broker, COMMANDS, expired)
            assert rejection["reason"] == "expired"
            assert await request_command(broker, topic, expired) == rejection
            checked_at = datetime.now(UTC)
            with httpx.Client(base_url="http://iot:8000", timeout=2) as iot:
                headers = {
                    "Authorization": f"Bearer {os.environ['AUTH_GW_IOT_TOKEN']}",
                    "X-User-Role": "operator",
                    "X-User-ID": str(uuid4()),
                }

                def locked_after_retries():
                    latest = iot.get(f"/operator/cars/{CAR}/telemetry", headers=headers)
                    payload = latest.raise_for_status().json()
                    return (
                        payload["doors_locked"]
                        and datetime.fromisoformat(payload["observed_at"]) > checked_at
                    )

                await eventually(locked_after_retries)
            assert (await request_command(broker, COMMANDS, wait_over))[
                "result"
            ] == "ok"
            assert (await request_command(broker, COMMANDS, command(CAR, "lock")))[
                "result"
            ] == "ok"

    asyncio.run(exercise())


def test_iot_discards_mismatched_confirmation_and_bounds_device_wait():
    async def exercise():
        async with await broker_connect() as broker:
            car_id = str(uuid4())
            subscription = await broker.subscribe(f"iot.v1.device.{car_id}.commands")
            await broker.flush()
            body = command(car_id, "unlock")
            deadline = datetime.now(UTC) + timedelta(seconds=6)
            request = asyncio.create_task(
                request_command(broker, COMMANDS, body, deadline, timeout=0.5)
            )
            message = await subscription.next_msg(timeout=1)
            assert message.headers["X-Command-Deadline"] == stamp(deadline)
            await message.respond(
                encode(confirmation(body) | {"request_id": str(uuid4())})
            )
            with pytest.raises(nats.errors.TimeoutError):
                await request

            request = asyncio.create_task(
                request_command(broker, COMMANDS, body, deadline, timeout=3.5)
            )
            message = await subscription.next_msg(timeout=1)
            await asyncio.sleep(2.7)
            await message.respond(encode(confirmation(body)))
            with pytest.raises(nats.errors.TimeoutError):
                await request

            short_deadline = datetime.now(UTC) + timedelta(seconds=0.2)
            request = asyncio.create_task(
                request_command(broker, COMMANDS, body, short_deadline, timeout=0.5)
            )
            message = await subscription.next_msg(timeout=1)
            await asyncio.sleep(0.3)
            await message.respond(encode(confirmation(body)))
            with pytest.raises(nats.errors.TimeoutError):
                await request

            retry = asyncio.create_task(request_command(broker, COMMANDS, body))
            message = await subscription.next_msg(timeout=1)
            success = confirmation(body)
            await message.respond(encode(success))
            assert await retry == success
            await subscription.unsubscribe()
            await broker.flush()
            assert await request_command(broker, COMMANDS, body, timeout=0.5) == success

    asyncio.run(exercise())


def car_is_visible(edge, client):
    response = edge.get(
        "/cars/nearby?lat=55.7558&lon=37.6173&radius_m=2000", headers=client
    )
    return CAR in {car["car_id"] for car in response.raise_for_status().json()["items"]}


def projection(db, car_id):
    return db.execute(
        "SELECT occupied, rental_version FROM cars WHERE car_id = %s", (car_id,)
    ).fetchone()


def projected_position(db, car_id):
    return db.execute(
        """
        SELECT ST_Y(position::geometry), ST_X(position::geometry), position_observed_at
        FROM cars WHERE car_id = %s
        """,
        (car_id,),
    ).fetchone()


def event_processed(db, event):
    return db.execute(
        "SELECT 1 FROM processed_events WHERE event_id = %s", (event["event_id"],)
    ).fetchone()


async def wait_for_redelivery(js, sequence):
    async with asyncio.timeout(8):
        while True:
            info = await js.consumer_info("RENTAL_EVENTS", "fleet-v1")
            if info.delivered.stream_seq >= sequence and info.num_redelivered:
                return
            await asyncio.sleep(0.1)


def occupancy(car_id, version, occupied):
    return {
        "event_id": str(uuid4()),
        "request_id": str(uuid4()),
        "occurred_at": stamp(datetime.now(UTC)),
        "data": {
            "booking_id": str(uuid4()),
            "car_id": car_id,
            "car_version": version,
            "occupied": occupied,
        },
    }


def sample(car_id, observed_at, position=None):
    return {
        "car_id": car_id,
        "observed_at": stamp(observed_at),
        "position": position or CENTER,
        "doors_locked": True,
        "ignition_on": False,
        "fuel_pct": 80,
    }


def command(car_id, action, *, valid_until=None):
    return {
        "command_id": str(uuid4()),
        "request_id": str(uuid4()),
        "car_id": car_id,
        "action": action,
        "valid_until": stamp(valid_until or datetime.now(UTC) + timedelta(seconds=30)),
    }


def confirmation(body):
    return {key: value for key, value in body.items() if key != "valid_until"} | {
        "result": "ok",
        "reason": None,
        "confirmed_at": stamp(datetime.now(UTC)),
    }


async def request_command(broker, subject, body, deadline=None, *, timeout=3):
    response = await broker.request(
        subject,
        encode(body),
        headers={
            "X-Command-Deadline": stamp(
                deadline or datetime.now(UTC) + timedelta(seconds=3)
            )
        },
        timeout=timeout,
    )
    return json.loads(response.data)


def stamp(value):
    return value.isoformat().replace("+00:00", "Z")


def encode(payload):
    return json.dumps(payload).encode()


async def eventually(condition):
    deadline = time.monotonic() + 8
    while time.monotonic() < deadline:
        if result := condition():
            return result
        await asyncio.sleep(0.1)
    raise AssertionError("Timed out waiting for the projected state")


async def next_telemetry(subscription, car_id, timeout=2):
    async with asyncio.timeout(timeout):
        while True:
            telemetry = json.loads((await subscription.next_msg()).data)
            if telemetry["car_id"] == car_id:
                return telemetry


@pytest.fixture
def projection_car(fleet_db):
    car_id = str(uuid4())
    fleet_db.execute(
        """
        INSERT INTO cars (car_id, plate, model, tariff_id, enabled, position)
        SELECT %s, %s, model, tariff_id, enabled, position FROM cars WHERE car_id = %s
        """,
        (car_id, car_id, CAR_WITHOUT_DEVICE),
    )
    try:
        yield car_id
    finally:
        fleet_db.execute("DELETE FROM cars WHERE car_id = %s", (car_id,))


def test_restarted_simulator_keeps_position_and_fuel(monkeypatch):
    car_id = uuid4()
    monkeypatch.setattr(simulator, "CAR_ID", car_id)
    position = {"lat": 55.7564, "lon": 37.6191}
    previous = sample(str(car_id), datetime.now(UTC) - timedelta(seconds=7), position)
    previous["fuel_pct"] = 67.5

    async def exercise():
        store = RedisTelematics()
        try:
            telemetry = Telemetry.model_validate_json(encode(previous))
            assert await store.accept(telemetry, encode(previous))

            broker = AsyncMock(spec=nats.aio.client.Client)
            broker.publish.side_effect = asyncio.CancelledError
            with pytest.raises(asyncio.CancelledError):
                await simulator.Simulator(broker, store).run()

            subject, payload = broker.publish.await_args.args
            assert subject == RAW
            latest = json.loads(payload)
            assert latest["position"] == position
            assert latest["fuel_pct"] == previous["fuel_pct"]
            assert latest["doors_locked"] and not latest["ignition_on"]
        finally:
            await store.redis.aclose()

    asyncio.run(exercise())
