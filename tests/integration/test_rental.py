import asyncio
import json
import os
import time
from collections.abc import Callable, Iterator
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Thread
from typing import Any
from uuid import UUID, uuid4

import httpx
import nats
import pytest
from nats.aio.client import Client
from nats.aio.msg import Msg
from nats.aio.subscription import Subscription
from psycopg import Connection
from redis import Redis

from tests.integration.test_auth_gateway import bearer, error, register_driver
from tests.integration.test_infrastructure import broker_connect, require_row

CAR = "00000000-0000-4000-8000-000000000201"
OTHER_CAR = "00000000-0000-4000-8000-000000000202"
CENTER = {"lat": 55.7558, "lon": 37.6173}
OUTSIDE = {"lat": 55.6, "lon": 37.6}


def test_booking_checks_license_and_replays_only_the_same_request(
    edge: httpx.Client,
    operator: dict[str, str],
) -> None:
    user, client = register_driver(edge)
    booking = {"car_id": CAR}
    request = client | {"Idempotency-Key": str(uuid4())}
    denied = post(edge, "/bookings", request, booking)
    error(denied, 403, "license_unverified")
    verify(edge, operator, user, client)
    created = post(edge, "/bookings", request, booking)
    assert created.status_code == 201
    saved = created.json()
    assert saved["status"] == "active"
    assert saved["car_id"] == CAR
    assert datetime.fromisoformat(saved["expires_at"]) - datetime.fromisoformat(
        saved["created_at"],
    ) == timedelta(minutes=10)
    repeated = post(edge, "/bookings", request, booking)
    assert repeated.status_code == 201
    assert repeated.json() == saved
    assert repeated.headers["X-Request-ID"] != created.headers["X-Request-ID"]
    error(
        post(edge, "/bookings", request, {"car_id": OTHER_CAR}),
        409,
        "idempotency_conflict",
    )
    _, stranger = register_driver(edge)
    path = f"/bookings/{saved['booking_id']}"
    error(edge.get(path, headers=stranger), 404, "not_found")
    assert edge.get("/rentals/active", headers=client).json() == {
        "booking": saved,
        "trip": None,
    }
    cancel(edge, client, saved)
    assert edge.get("/rentals/active", headers=client).json() == {
        "booking": None,
        "trip": None,
    }


@pytest.mark.parametrize("same_client", [False, True])
def test_database_rejects_concurrent_active_slots(
    edge: httpx.Client,
    operator: dict[str, str],
    same_client: bool,
    rental_db: Connection[tuple[Any, ...]],
) -> None:
    first = verified_driver(edge, operator)
    second = first if same_client else verified_driver(edge, operator)
    with ThreadPoolExecutor(max_workers=2) as pool:
        with rental_db.transaction():
            rental_db.execute("LOCK TABLE active_rentals IN SHARE MODE")
            one = pool.submit(post, edge, "/bookings", first, {"car_id": CAR})
            two = pool.submit(
                post,
                edge,
                "/bookings",
                second,
                {"car_id": OTHER_CAR if same_client else CAR},
            )
            poll(lambda: blocked_inserts(rental_db) == 2)
        replies = [(one.result(), first), (two.result(), second)]
    winner, loser = sorted(replies, key=lambda reply: reply[0].status_code)
    assert winner[0].status_code == 201
    try:
        error(loser[0], 409, "client_busy" if same_client else "car_unavailable")
    finally:
        cancel(edge, winner[1], winner[0].json())


def test_expiration_survives_missing_redis_key_and_releases_the_slot(
    edge: httpx.Client,
    operator: dict[str, str],
    rental_db: Connection[tuple[Any, ...]],
    rental_redis: Redis,
) -> None:
    client = verified_driver(edge, operator)
    booking = make_booking(edge, client)
    booking_id = booking["booking_id"]
    key = f"rental:booking:{booking_id}"
    assert rental_redis.get(key) is not None
    rental_redis.delete(key)
    expired = backdate(rental_db, booking_id)
    path = f"/bookings/{booking_id}"
    request = post(edge, path + "/cancel", client)
    error(request, 409, "booking_inactive")
    assert edge.get(path, headers=client).json()["status"] == "expired"
    assert edge.get("/rentals/active", headers=client).json() == {
        "booking": None,
        "trip": None,
    }
    second = make_booking(edge, client)
    rental_redis.delete(f"rental:booking:{second['booking_id']}")
    backdate(rental_db, second["booking_id"])
    poll(
        lambda: require_row(
            rental_db.execute(
                "SELECT status = 'expired' FROM bookings WHERE booking_id = %s",
                (second["booking_id"],),
            ).fetchone()
        )[0],
    )
    (event,) = require_row(
        rental_db.execute(
            """
        SELECT body FROM outbox_events
        WHERE subject = 'rental.v1.booking.expired' AND body->'data'->>'booking_id' = %s
        """,
            (booking_id,),
        ).fetchone()
    )
    assert event["data"] == {
        "booking_id": booking_id,
        "car_id": CAR,
        "car_version": event["data"]["car_version"],
        "occupied": False,
    }
    assert datetime.fromisoformat(event["occurred_at"]) >= expired


def test_start_times_out_with_no_confirmation_and_can_be_cancelled(
    edge: httpx.Client,
    operator: dict[str, str],
    rental_db: Connection[tuple[Any, ...]],
) -> None:
    client = verified_driver(edge, operator)
    booking = make_booking(edge, client)
    path = f"/bookings/{booking['booking_id']}/start"
    headers = client | {"Idempotency-Key": str(uuid4())}
    started = time.monotonic()
    response = post(edge, path, headers)
    elapsed = time.monotonic() - started
    error(response, 504, "vehicle_timeout")
    assert 2.8 <= elapsed < 5
    assert edge.get("/rentals/active", headers=client).json()["booking"] == booking
    command_id, status = require_row(
        rental_db.execute(
            "SELECT command_id, response_status FROM request_operations WHERE path = "
            "%s",
            (path,),
        ).fetchone()
    )
    assert isinstance(command_id, UUID)
    assert status is None
    error(post(edge, path, client), 409, "operation_in_progress")
    cancel(edge, client, booking)
    error(post(edge, path, headers), 409, "booking_inactive")


def test_finish_and_webhook_preserve_the_amount_and_emit_once(
    edge: httpx.Client,
    operator: dict[str, str],
    rental_db: Connection[tuple[Any, ...]],
    upstream: "Upstream",
    edit_tariff: Callable[[int], None],
) -> None:
    client = verified_driver(edge, operator)
    drive_rate = 2**62 + 1190
    edit_tariff(drive_rate)
    booking = make_booking(edge, client)
    edit_tariff(100)
    booking_path = f"/bookings/{booking['booking_id']}/start"
    with ThreadPoolExecutor() as pool:
        starter = asyncio.run_coroutine_threadsafe(
            answer_commands(upstream),
            upstream.loop,
        )
        trip = post(edge, booking_path, client).raise_for_status().json()
        assert trip["status"] == "driving"
        command = starter.result(timeout=3)
        assert command["action"] == "unlock"
        assert command["valid_until"] == booking["expires_at"]
        assert edge.get("/rentals/active", headers=client).json() == {
            "booking": None,
            "trip": trip,
        }
        error(
            post(edge, "/bookings", client, {"car_id": OTHER_CAR}),
            409,
            "client_busy",
        )
        path = f"/trips/{trip['trip_id']}"
        error(post(edge, path + "/resume", client), 409, "invalid_trip_state")
        assert post(edge, path + "/wait", client).json()["status"] == "waiting"
        assert post(edge, path + "/resume", client).json()["status"] == "driving"
        notification = {
            "event_id": str(uuid4()),
            "trip_id": trip["trip_id"],
            "amount_kopecks": 0,
            "status": "succeeded",
        }
        payment_path = "/payments/webhook"
        error(
            edge.post(payment_path, headers=operator, json=notification),
            409,
            "payment_not_pending",
        )
        check_finish_zone(upstream, edge, path, client)
        locker = asyncio.run_coroutine_threadsafe(
            answer_commands(upstream),
            upstream.loop,
        )
        finish_headers = client | {"Idempotency-Key": str(uuid4())}
        finished = (
            post(edge, path + "/finish", finish_headers).raise_for_status().json()
        )
        command = locker.result(timeout=3)
        assert command["action"] == "lock"
        assert finished["status"] == "finished"
        assert finished["payment_status"] == "pending"
        assert finished["ended_at"] == upstream.confirmed_at
        charge = rental_db.execute(
            """
            SELECT sum(round(extract(epoch FROM ended_at - started_at)
                             * CASE mode WHEN 'driving' THEN %s ELSE 450 END / 60))
            FROM trip_segments WHERE trip_id = %s
            """,
            (drive_rate, trip["trip_id"]),
        ).fetchone()
        assert charge == (finished["total_kopecks"],)
        notification["amount_kopecks"] = finished["total_kopecks"]
        invalid = notification | {"amount_kopecks": notification["amount_kopecks"] + 1}
        error(
            edge.post(payment_path, headers=operator, json=invalid),
            409,
            "payment_amount_mismatch",
        )
        error(
            edge.post(payment_path, headers=client, json=notification),
            403,
            "forbidden",
        )
        a, b = (
            pool.submit(edge.post, payment_path, headers=operator, json=notification)
            for _ in range(2)
        )
        assert (
            a.result().raise_for_status().json()
            == b.result().raise_for_status().json()
            == {"status": "ok"}
        )
        error(
            edge.post(payment_path, headers=operator, json=invalid),
            409,
            "payment_event_conflict",
        )
        error(
            edge.post(
                payment_path,
                headers=operator,
                json=notification | {"event_id": str(uuid4())},
            ),
            409,
            "payment_not_pending",
        )
        error(
            edge.post(
                payment_path,
                headers=operator,
                json=notification | {"trip_id": str(uuid4())},
            ),
            409,
            "payment_event_conflict",
        )
        assert post(edge, path + "/finish", finish_headers).json() == finished
        paid = finished | {"payment_status": "paid"}
        assert edge.get(path, headers=client).json() == paid
        assert edge.get("/trips", headers=client).json()["items"] == [paid]
        assert edge.get("/rentals/active", headers=client).json() == {
            "booking": None,
            "trip": None,
        }
    assert_trip_events(rental_db, trip, finished, notification)


def test_sender_and_client_role_are_checked_by_rental() -> None:
    with httpx.Client(base_url="http://rental:8000", timeout=5) as rental:
        error(rental.get("/rentals/active"), 401, "unauthorized")
        gateway = bearer(os.environ["AUTH_GW_RENTAL_TOKEN"]) | {
            "X-User-ID": str(uuid4()),
            "X-User-Role": "operator",
        }
        error(rental.get("/rentals/active", headers=gateway), 403, "forbidden")
        assert rental.get("/health").json() == {"status": "ok"}
        assert "rental_http_requests_total" in rental.get("/metrics").text


@pytest.fixture
def rental_redis() -> Iterator[Redis]:
    with Redis(
        host="redis",
        username="rental",
        password=os.environ["REDIS_RENTAL_PASSWORD"],
        socket_timeout=2,
    ) as connection:
        yield connection


def verify(
    edge: httpx.Client,
    operator: dict[str, str],
    user: dict[str, Any],
    client: dict[str, str],
) -> None:
    license_data = {
        "number": str(uuid4().int % 10**10).zfill(10),
        "expires_on": "2099-12-31",
    }
    edge.put("/auth/me/license", headers=client, json=license_data).raise_for_status()
    route = f"/operator/users/{user['user_id']}/license/verification"
    edge.put(
        route,
        headers=operator,
        json=license_data | {"status": "verified"},
    ).raise_for_status()


def verified_driver(edge: httpx.Client, operator: dict[str, str]) -> dict[str, str]:
    user, client = register_driver(edge)
    verify(edge, operator, user, client)
    return client


def post(
    edge: httpx.Client,
    path: str,
    headers: dict[str, str],
    body: dict[str, Any] | None = None,
) -> httpx.Response:
    return edge.post(
        path,
        headers={"Idempotency-Key": str(uuid4())} | headers,
        json=body or {},
    )


def make_booking(edge: httpx.Client, client: dict[str, str]) -> dict[str, Any]:
    booking: dict[str, Any] = (
        post(edge, "/bookings", client, {"car_id": CAR}).raise_for_status().json()
    )
    return booking


def cancel(
    edge: httpx.Client,
    client: dict[str, str],
    booking: dict[str, Any],
) -> dict[str, Any]:
    result: dict[str, Any] = (
        post(edge, f"/bookings/{booking['booking_id']}/cancel", client)
        .raise_for_status()
        .json()
    )
    return result


async def assert_published(rows: list[tuple[Any, ...]]) -> None:
    async with await broker_connect() as client:
        jetstream = client.jetstream(timeout=2)
        stream = (await jetstream.stream_info("RENTAL_EVENTS")).config
        assert stream.subjects == ["rental.v1.>"]
        assert stream.max_age == 7 * 86400
        assert stream.storage == "file"
        pending = {str(event_id): (subject, body) for subject, event_id, body in rows}
        consumer = await jetstream.pull_subscribe("rental.v1.>", stream="RENTAL_EVENTS")
        deadline = time.monotonic() + 8
        while pending:
            messages = await consumer.fetch(
                20,
                timeout=max(0.1, deadline - time.monotonic()),
            )
            for message in messages:
                await message.ack()
                assert message.headers is not None
                event_id = message.headers["Nats-Msg-Id"]
                if event_id in pending:
                    subject, data = pending.pop(event_id)
                    assert message.subject == subject
                    assert json.loads(message.data) == data


async def answer_commands(upstream: "Upstream") -> dict[str, Any]:
    message, command, deadline = await receive_command(upstream)
    confirmed_at = datetime.now(UTC)
    assert confirmed_at < deadline <= confirmed_at + timedelta(seconds=3)
    if command["action"] == "lock":
        assert datetime.fromisoformat(command["valid_until"]) == deadline
    upstream.confirmed_at = confirmed_at.isoformat().replace("+00:00", "Z")
    await send_confirmation(message, command, confirmed_at)
    return command


async def receive_command(upstream: "Upstream") -> tuple[Msg, dict[str, Any], datetime]:
    message = await upstream.commands.next_msg(timeout=5)
    command = json.loads(message.data)
    assert message.headers is not None
    deadline = datetime.fromisoformat(message.headers["X-Command-Deadline"])
    return message, command, deadline


async def send_confirmation(
    message: Msg,
    command: dict[str, Any],
    confirmed_at: datetime,
) -> None:
    answer = {key: value for key, value in command.items() if key != "valid_until"}
    await message.respond(
        json.dumps(
            answer
            | {
                "result": "ok",
                "reason": None,
                "confirmed_at": confirmed_at.isoformat().replace("+00:00", "Z"),
            },
        ).encode(),
    )


@pytest.fixture
def upstream() -> Iterator["Upstream"]:
    loop = asyncio.new_event_loop()
    thread = Thread(target=loop.run_forever)
    thread.start()

    async def connect() -> tuple[Client, Subscription]:
        broker = await broker_connect()
        commands = await broker.subscribe("iot.v1.commands")
        await broker.flush()
        return broker, commands

    try:
        broker, commands = asyncio.run_coroutine_threadsafe(connect(), loop).result(
            timeout=5,
        )
        try:
            with Upstream(("telemetry-probe", 8002), TelemetryProbe) as server:
                server.loop = loop
                server.commands = commands
                server.position = CENTER
                telemetry = Thread(target=server.serve_forever)
                telemetry.start()
                try:
                    yield server
                finally:
                    server.shutdown()
                    telemetry.join()
        finally:
            asyncio.run_coroutine_threadsafe(broker.close(), loop).result(timeout=5)
    finally:
        loop.call_soon_threadsafe(loop.stop)
        thread.join()
        loop.close()


class TelemetryProbe(BaseHTTPRequestHandler):
    def do_GET(self) -> None:
        assert isinstance(self.server, Upstream)
        valid_token = f"Bearer {os.environ['RENTAL_IOT_TOKEN']}"
        if self.headers.get("Authorization") != valid_token:
            self.send_error(401)
            return
        if self.path != f"/internal/v1/cars/{CAR}/telemetry":
            self.send_error(400)
            return
        request_id = self.headers["X-Request-ID"]
        assert str(UUID(request_id)) == request_id
        assert self.headers.get("X-User-ID") is None
        if self.server.position is None:
            self.send_error(404)
            return
        payload = json.dumps({"position": self.server.position}).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)


def test_start_budget_includes_waiting_for_the_booking_lock(
    edge: httpx.Client,
    operator: dict[str, str],
    rental_db: Connection[tuple[Any, ...]],
    upstream: "Upstream",
) -> None:
    client = verified_driver(edge, operator)
    booking = make_booking(edge, client)
    booking_id = booking["booking_id"]
    path = f"/bookings/{booking_id}/start"
    with ThreadPoolExecutor() as pool, rental_db.transaction():
        rental_db.execute(
            "SELECT 1 FROM bookings WHERE booking_id = %s FOR UPDATE",
            (booking_id,),
        )
        started = time.monotonic()
        result = pool.submit(post, edge, path, client)
        error(result.result(timeout=4.5), 504, "vehicle_timeout")
        assert 2.8 <= time.monotonic() - started < 4.5
    attempt = asyncio.run_coroutine_threadsafe(
        upstream.commands.next_msg(timeout=0.3),
        upstream.loop,
    )
    with pytest.raises(nats.errors.TimeoutError):
        attempt.result(timeout=2)
    cancel(edge, client, booking)


def test_unlock_confirmation_after_expiry_does_not_create_a_trip(
    edge: httpx.Client,
    operator: dict[str, str],
    rental_db: Connection[tuple[Any, ...]],
    upstream: "Upstream",
) -> None:
    client = verified_driver(edge, operator)
    booking = make_booking(edge, client)
    booking_id = booking["booking_id"]
    path = f"/bookings/{booking_id}/start"
    with ThreadPoolExecutor() as pool:
        result = pool.submit(post, edge, path, client)
        message, command, _ = asyncio.run_coroutine_threadsafe(
            receive_command(upstream),
            upstream.loop,
        ).result(timeout=3)
        confirmed_at = datetime.now(UTC)
        with rental_db.transaction():
            backdate(rental_db, booking_id)
            asyncio.run_coroutine_threadsafe(
                send_confirmation(message, command, confirmed_at),
                upstream.loop,
            ).result(timeout=3)
        error(result.result(), 409, "booking_inactive")
    assert (
        edge.get(f"/bookings/{booking_id}", headers=client).json()["status"]
        == "expired"
    )
    assert rental_db.execute(
        "SELECT count(*) FROM trips WHERE booking_id = %s",
        (booking_id,),
    ).fetchone() == (0,)


@pytest.mark.parametrize("timestamp", ["valid", "before_segment", "at_expiry"])
def test_lock_retry_keeps_command_and_zone_and_checks_timestamp(
    edge: httpx.Client,
    operator: dict[str, str],
    rental_db: Connection[tuple[Any, ...]],
    upstream: "Upstream",
    timestamp: str,
) -> None:
    client = verified_driver(edge, operator)
    booking = make_booking(edge, client)
    started = asyncio.run_coroutine_threadsafe(answer_commands(upstream), upstream.loop)
    trip = (
        post(edge, f"/bookings/{booking['booking_id']}/start", client)
        .raise_for_status()
        .json()
    )
    started.result(timeout=3)
    path = f"/trips/{trip['trip_id']}"
    headers = client | {"Idempotency-Key": str(uuid4())}

    with ThreadPoolExecutor() as pool:
        result = pool.submit(post, edge, path + "/finish", headers)
        message, command, deadline = asyncio.run_coroutine_threadsafe(
            receive_command(upstream),
            upstream.loop,
        ).result(timeout=3)
        assert datetime.fromisoformat(command["valid_until"]) == deadline
        initial_confirmed_at = datetime.now(UTC)
        error(post(edge, path + "/wait", client), 409, "operation_in_progress")
        error(post(edge, path + "/finish", client), 409, "operation_in_progress")
        asyncio.run_coroutine_threadsafe(
            send_confirmation(
                message,
                command | {"command_id": str(uuid4())},
                datetime.now(UTC),
            ),
            upstream.loop,
        ).result(timeout=3)
        first = result.result()
        error(first, 504, "vehicle_timeout")
        assert command["request_id"] == first.headers["X-Request-ID"]

        upstream.position = OUTSIDE
        retry = pool.submit(post, edge, path + "/finish", headers)
        message, repeated, retry_deadline = asyncio.run_coroutine_threadsafe(
            receive_command(upstream),
            upstream.loop,
        ).result(timeout=3)
        assert repeated == command
        assert retry_deadline > deadline
        too_early = datetime.fromisoformat(trip["started_at"]) - timedelta(
            microseconds=1,
        )
        confirmed_at = {
            "valid": initial_confirmed_at,
            "before_segment": too_early,
            "at_expiry": deadline,
        }[timestamp]
        asyncio.run_coroutine_threadsafe(
            send_confirmation(message, repeated, confirmed_at),
            upstream.loop,
        ).result(timeout=3)
        if timestamp == "valid":
            finished = retry.result().raise_for_status().json()
            assert finished["ended_at"] == initial_confirmed_at.isoformat().replace(
                "+00:00",
                "Z",
            )
            event = finished_event(rental_db, trip)
            assert event["request_id"] == retry.result().headers["X-Request-ID"]
            assert (
                event["data"]["finish_zone_id"]
                == "00000000-0000-4000-8000-000000000301"
            )
            return
        rejected = retry.result()
        error(rejected, 409, "vehicle_rejected")
        assert rejected.headers["X-Request-ID"] != command["request_id"]
        error(post(edge, path + "/finish", headers), 409, "vehicle_rejected")
        assert edge.get(path, headers=client).json() == trip
        error(post(edge, path + "/finish", client), 409, "outside_finish_zone")

    upstream.position = CENTER
    last = asyncio.run_coroutine_threadsafe(answer_commands(upstream), upstream.loop)
    finished = post(edge, path + "/finish", client).raise_for_status().json()
    assert finished["status"] == "finished"
    assert last.result(timeout=3)["command_id"] != command["command_id"]


def test_outbox_retains_an_event_until_jetstream_accepts_it(
    edge: httpx.Client,
    operator: dict[str, str],
    rental_db: Connection[tuple[Any, ...]],
) -> None:
    driver = verified_driver(edge, operator)

    async def reject_then_accept() -> None:
        async with await broker_connect() as broker:
            js = broker.jetstream(timeout=2)
            initial = await js.stream_info("RENTAL_EVENTS")
            poll(
                lambda: (
                    not rental_db.execute(
                        "SELECT 1 FROM outbox_events WHERE published_at IS NULL LIMIT "
                        "1",
                    ).fetchone()
                ),
            )
            await js.update_stream(replace(initial.config, max_msg_size=1))
            try:
                booking = make_booking(edge, driver)
                row = load_booking_event(rental_db, booking)
                await asyncio.sleep(1)
                assert load_booking_event(rental_db, booking) == row
                assert row[3] is None
            finally:
                await js.update_stream(initial.config)

        poll(lambda: load_booking_event(rental_db, booking)[3] is not None)
        await assert_published([row[:3]])
        cancel(edge, driver, booking)

    asyncio.run(reject_then_accept())


def backdate(db: Connection[tuple[Any, ...]], booking_id: str) -> datetime:
    result: datetime = require_row(
        db.execute(
            """
        WITH deadline AS (SELECT clock_timestamp() - interval '1 second' AS now)
        UPDATE bookings SET expires_at = deadline.now,
                            created_at = deadline.now - interval '10 minutes'
        FROM deadline WHERE booking_id = %s RETURNING expires_at
        """,
            (booking_id,),
        ).fetchone()
    )[0]
    return result


def poll(condition: Callable[[], object]) -> None:
    deadline = time.monotonic() + 7
    while time.monotonic() < deadline:
        if condition():
            return
        time.sleep(0.05)
    assert condition()


def load_booking_event(
    db: Connection[tuple[Any, ...]],
    booking: dict[str, Any],
) -> tuple[Any, ...]:
    return require_row(
        db.execute(
            """
        SELECT subject, event_id, body, published_at FROM outbox_events
        WHERE subject = 'rental.v1.booking.created' AND body->'data'->>'booking_id' = %s
        """,
            (booking["booking_id"],),
        ).fetchone()
    )


def blocked_inserts(
    db: Connection[tuple[Any, ...]],
    table: str = "active_rentals",
) -> int:
    db.execute("SELECT pg_stat_clear_snapshot()")
    result: int = require_row(
        db.execute(
            """
        SELECT count(*) FROM pg_stat_activity
        WHERE datname = 'rental' AND wait_event_type = 'Lock'
          AND query LIKE %s
        """,
            (f"%INSERT INTO {table}%",),
        ).fetchone()
    )[0]
    return result


def finished_event(
    db: Connection[tuple[Any, ...]],
    trip: dict[str, Any],
) -> dict[str, Any]:
    result: dict[str, Any] = require_row(
        db.execute(
            """
        SELECT body FROM outbox_events WHERE subject = 'rental.v1.trip.finished'
        AND body->'data'->>'trip_id' = %s
        """,
            (trip["trip_id"],),
        ).fetchone()
    )[0]
    return result


@pytest.fixture
def edit_tariff(
    edge: httpx.Client,
    operator: dict[str, str],
    fleet_db: Connection[tuple[Any, ...]],
) -> Iterator[Callable[[int], None]]:
    tariff_id, original, waiting = require_row(
        fleet_db.execute(
            """
        SELECT tariff_id, drive_kopecks_per_min, wait_kopecks_per_min
        FROM tariffs WHERE name = 'Эконом'
        """,
        ).fetchone()
    )

    def change(rate: int) -> None:
        edge.put(
            f"/operator/tariffs/{tariff_id}",
            headers=operator,
            json={
                "name": "Эконом",
                "drive_kopecks_per_min": rate,
                "wait_kopecks_per_min": int(waiting),
            },
        ).raise_for_status()

    yield change
    fleet_db.execute(
        "UPDATE tariffs SET drive_kopecks_per_min = %s WHERE tariff_id = %s",
        (original, tariff_id),
    )


def test_booking_cannot_start_before_its_database_creation_time(
    edge: httpx.Client,
    operator: dict[str, str],
    rental_db: Connection[tuple[Any, ...]],
) -> None:
    client = verified_driver(edge, operator)
    booking = make_booking(edge, client)
    booking_id = booking["booking_id"]
    rental_db.execute(
        """
        WITH future AS (SELECT clock_timestamp() + interval '1 minute' AS now)
        UPDATE bookings SET created_at = future.now,
                            expires_at = future.now + interval '10 minutes'
        FROM future WHERE booking_id = %s
        """,
        (booking_id,),
    )
    try:
        error(
            post(edge, f"/bookings/{booking_id}/start", client),
            409,
            "booking_inactive",
        )
        assert edge.get("/rentals/active", headers=client).json() == {
            "booking": None,
            "trip": None,
        }
    finally:
        rental_db.execute(
            "UPDATE bookings SET created_at = %s, expires_at = %s WHERE booking_id = "
            "%s",
            (booking["created_at"], booking["expires_at"], booking_id),
        )
        cancel(edge, client, booking)


def test_finish_budget_includes_saving_the_command(
    edge: httpx.Client,
    operator: dict[str, str],
    rental_db: Connection[tuple[Any, ...]],
    upstream: "Upstream",
) -> None:
    client = verified_driver(edge, operator)
    booking = make_booking(edge, client)
    started = asyncio.run_coroutine_threadsafe(answer_commands(upstream), upstream.loop)
    trip = (
        post(edge, f"/bookings/{booking['booking_id']}/start", client)
        .raise_for_status()
        .json()
    )
    started.result(timeout=3)
    path = f"/trips/{trip['trip_id']}"
    with ThreadPoolExecutor() as pool, rental_db.transaction():
        rental_db.execute("LOCK TABLE request_operations IN SHARE MODE")
        finish = pool.submit(post, edge, path + "/finish", client)
        poll(lambda: blocked_inserts(rental_db, "request_operations") == 1)
        error(finish.result(timeout=4.5), 504, "vehicle_timeout")

    waiting = post(edge, path + "/wait", client).raise_for_status().json()
    assert waiting["status"] == "waiting"
    locked = asyncio.run_coroutine_threadsafe(answer_commands(upstream), upstream.loop)
    finished = post(edge, path + "/finish", client).raise_for_status().json()
    assert finished["status"] == "finished"
    locked.result(timeout=3)


class Upstream(ThreadingHTTPServer):
    loop: asyncio.AbstractEventLoop
    commands: Subscription
    position: dict[str, float] | None
    confirmed_at: str


def assert_trip_events(
    rental_db: Connection[tuple[Any, ...]],
    trip: dict[str, Any],
    finished: dict[str, Any],
    notification: dict[str, Any],
) -> None:
    topics = (
        "trip.started",
        "trip.mode_changed",
        "trip.mode_changed",
        "trip.finished",
        "payment.succeeded",
    )
    rows = rental_db.execute(
        """
        SELECT subject, event_id, body FROM outbox_events
        WHERE body->'data'->>'trip_id' = %s ORDER BY occurred_at
        """,
        (trip["trip_id"],),
    ).fetchall()
    assert tuple(subject for subject, _, _ in rows) == tuple(
        f"rental.v1.{topic}" for topic in topics
    )
    assert rows[-2][2]["data"]["ended_at"] == finished["ended_at"]
    assert rows[-1][2]["data"] == {
        "trip_id": trip["trip_id"],
        "payment_event_id": notification["event_id"],
        "amount_kopecks": finished["total_kopecks"],
    }
    asyncio.run(assert_published(rows))


def check_finish_zone(
    upstream: Upstream, edge: httpx.Client, path: str, client: dict[str, str]
) -> None:
    upstream.position = None
    error(post(edge, path + "/finish", client), 409, "telemetry_unavailable")
    upstream.position = OUTSIDE
    error(post(edge, path + "/finish", client), 409, "outside_finish_zone")
    upstream.position = CENTER
