import asyncio
import json
import math
import time
from collections.abc import Iterator
from datetime import UTC, datetime
from typing import Any
from uuid import uuid4

import httpx
import pytest
from nats.aio.msg import Msg
from psycopg import Connection

from services.telematics import LATEST_TOPIC, RAW_TOPIC
from tests.integration.test_infrastructure import (
    broker_connect,
    redis_user,
    require_row,
)
from tests.integration.test_iot import CAR_WITHOUT_DEVICE, encode, sample
from tests.integration.test_rental import (
    CAR,
    CENTER,
    make_booking,
    post,
    verified_driver,
)

CARS = 1000
TELEMETRY_CARS = 500
INTERVAL = 5
WAVES = 12


@pytest.fixture
def load_cars(fleet_db: Connection[tuple[Any, ...]]) -> Iterator[list[tuple[int, str]]]:
    assert fleet_db.execute("SELECT count(*) FROM cars").fetchone() == (4,)
    rows = fleet_db.execute(
        """
        INSERT INTO cars (car_id, plate, model, tariff_id, enabled, position)
        SELECT gen_random_uuid(), 'B11-' || n, 'Kia Rio', tariff_id, true,
               ST_Point(37.611 + (n %% 30) * 0.0004,
                        55.751 + (n / 30) * 0.0003
                        + CASE WHEN n > 498 THEN 0.05 ELSE 0 END, 4326)
        FROM tariffs CROSS JOIN generate_series(1, %s) n
        WHERE name = 'Эконом'
        RETURNING car_id, plate
        """,
        (CARS - 4,),
    ).fetchall()
    try:
        assert fleet_db.execute("SELECT count(*) FROM cars").fetchone() == (CARS,)
        fleet_db.execute("ANALYZE cars")
        yield sorted((int(plate[4:]), str(car_id)) for car_id, plate in rows)
    finally:
        fleet_db.execute(
            "DELETE FROM cars WHERE car_id = ANY(%s)",
            ([row[0] for row in rows],),
        )


def test_geosearch_p95(
    edge: httpx.Client,
    driver: tuple[dict[str, Any], dict[str, str]],
    load_cars: list[tuple[int, str]],
) -> None:
    _, headers = driver
    expected = {CAR, CAR_WITHOUT_DEVICE} | {
        car_id for number, car_id in load_cars if number <= 498
    }
    query = CENTER | {"radius_m": 2000}
    durations = []
    samples = 100
    with httpx.Client(base_url=edge.base_url, headers=headers, timeout=5) as client:
        for index in range(10 + samples):
            started = time.perf_counter()
            response = client.get("/cars/nearby", params=query).raise_for_status()
            elapsed = time.perf_counter() - started
            result = response.json()["items"]
            assert len(result) == len(expected)
            assert {car["car_id"] for car in result} == expected
            assert all(0 <= car["distance_m"] <= query["radius_m"] for car in result)
            if index >= 10:
                durations.append(elapsed)
            time.sleep(0.125)
    p95 = percentile95(durations)
    print(  # noqa: T201
        f"geo cars={CARS} radius_m=2000 returned={len(expected)} samples={samples} "
        f"p95_ms={p95 * 1000:.2f} max_ms={max(durations) * 1000:.2f}",
    )
    assert p95 <= 0.300


def test_unlock_confirmation(
    edge: httpx.Client,
    operator: dict[str, str],
    rental_db: Connection[tuple[Any, ...]],
) -> None:
    headers = verified_driver(edge, operator)
    device_times = []
    response_times = []
    with (
        httpx.Client(base_url=edge.base_url, headers=headers, timeout=5) as client,
        redis_user("iot") as redis,
    ):
        client.get("/auth/me").raise_for_status()
        for _ in range(20):
            booking = make_booking(edge, headers)
            path = f"/bookings/{booking['booking_id']}/start"
            key = uuid4()
            requested_at = datetime.now(UTC)
            started = time.perf_counter()
            response = client.post(path, headers={"Idempotency-Key": str(key)}, json={})
            received_at = datetime.now(UTC)
            response_times.append(time.perf_counter() - started)
            assert response.status_code == 201, response.text
            trip = response.json()
            assert trip["car_id"] == CAR
            assert trip["status"] == "driving"
            (command_id,) = require_row(
                rental_db.execute(
                    "SELECT command_id FROM request_operations WHERE path = %s AND "
                    "idempotency_key = %s",
                    (path, key),
                ).fetchone()
            )
            confirmation = json.loads(redis.get(f"iot:command:{command_id}"))[
                "confirmation"
            ]
            assert confirmation["request_id"] == response.headers["X-Request-ID"]
            assert confirmation["command_id"] == str(command_id)
            assert confirmation["action"] == "unlock"
            assert confirmation["result"] == "ok"
            confirmed_at = datetime.fromisoformat(confirmation["confirmed_at"])
            assert requested_at <= confirmed_at <= received_at
            device_times.append((confirmed_at - requested_at).total_seconds())
            post(edge, f"/trips/{trip['trip_id']}/finish", headers).raise_for_status()
    print(  # noqa: T201
        f"unlock samples={len(device_times)} "
        f"confirmation_p95_ms={percentile95(device_times) * 1000:.2f} "
        f"confirmation_max_ms={max(device_times) * 1000:.2f} "
        f"response_max_ms={max(response_times) * 1000:.2f}",
    )
    assert max(device_times) <= 3


def test_telemetry_acceptance_and_fleet_lag(
    fleet_db: Connection[tuple[Any, ...]],
    load_cars: list[tuple[int, str]],
) -> None:
    car_ids = {car_id for _, car_id in load_cars[:TELEMETRY_CARS]}
    results = asyncio.run(measure_telemetry(fleet_db, car_ids))
    accepted = sum(result[0] for result in results)
    projected = sum(result[1] for result in results)
    expected = TELEMETRY_CARS * WAVES
    print(  # noqa: T201
        f"telemetry waves={WAVES} cars={TELEMETRY_CARS} interval_s={INTERVAL} "
        f"sent={expected} accepted={accepted} projected={projected}",
    )
    assert len(results) == WAVES
    assert all(result == (TELEMETRY_CARS, TELEMETRY_CARS) for result in results)


async def measure_telemetry(
    fleet_db: Connection[tuple[Any, ...]],
    car_ids: set[str],
) -> list[tuple[int, int]]:
    matching = set()
    observed_at = None
    deadline = 0.0

    async def observe(message: Msg) -> None:
        telemetry = json.loads(message.data)
        if (
            time.monotonic() < deadline
            and telemetry["car_id"] in car_ids
            and telemetry["observed_at"] == observed_at
        ):
            matching.add(telemetry["car_id"])

    results = []
    async with await broker_connect() as broker:
        await broker.subscribe(LATEST_TOPIC, cb=observe)
        await broker.flush()
        origin = time.monotonic()
        for wave in range(WAVES):
            started = time.monotonic()
            due = origin + wave * INTERVAL
            deadline = due + INTERVAL
            assert started - due < 0.25
            moment = datetime.now(UTC)
            observed_at = sample(next(iter(car_ids)), moment)["observed_at"]
            matching.clear()
            for car_id in car_ids:
                await broker.publish(RAW_TOPIC, encode(sample(car_id, moment)))
            await broker.flush(timeout=2)

            projected, iot_ms, fleet_ms = await measure_projection(
                fleet_db, car_ids, moment, matching, started, deadline
            )
            print(  # noqa: T201
                f"wave={wave + 1} offset_ms={(started - due) * 1000:.2f} "
                f"pending_iot={TELEMETRY_CARS - len(matching)} "
                f"pending_fleet={TELEMETRY_CARS - projected} "
                f"iot_complete_ms={iot_ms} fleet_complete_ms={fleet_ms}",
            )
            results.append((len(matching), projected))
            await asyncio.sleep(max(0, deadline - time.monotonic()))
    return results


def percentile95(samples: list[float]) -> float:
    return sorted(samples)[math.ceil(len(samples) * 0.95) - 1]


async def measure_projection(
    fleet_db: Connection[tuple[Any, ...]],
    car_ids: set[str],
    moment: datetime,
    matching: set[str],
    started: float,
    deadline: float,
) -> tuple[int, float | None, float | None]:
    projected = 0
    iot_ms = fleet_ms = None
    while time.monotonic() < deadline:
        if iot_ms is None and len(matching) == TELEMETRY_CARS:
            iot_ms = round((time.monotonic() - started) * 1000, 2)
        if fleet_ms is None:
            (count,) = require_row(
                fleet_db.execute(
                    "SELECT count(*) FROM cars WHERE car_id = ANY(%s::uuid[]) "
                    "AND position_observed_at = %s",
                    (list(car_ids), moment),
                ).fetchone()
            )
            checked_at = time.monotonic()
            if checked_at >= deadline:
                break
            projected = count
            if projected == TELEMETRY_CARS:
                fleet_ms = round((checked_at - started) * 1000, 2)
        if None not in (iot_ms, fleet_ms):
            break
        await asyncio.sleep(0.05)
    return projected, iot_ms, fleet_ms
