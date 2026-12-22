import asyncio
import json
import os
import time
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import uuid4

import httpx
import nats
import psycopg
import pytest
from nats.js.api import ConsumerInfo, PubAck
from nats.js.client import JetStreamContext
from prometheus_client.parser import text_string_to_metric_families
from psycopg import Connection, sql

from tests.integration.test_infrastructure import broker_connect, postgres
from tests.integration.test_iot import eventually
from tests.integration.test_rental import CAR, make_booking, post, verified_driver

SERVICES = {"auth-gw", "fleet", "rental", "iot", "analytics"}
STREAM = "RENTAL_EVENTS"
DURABLE = "analytics-v1"
PAYMENT = "rental.v1.payment.succeeded"


def test_analytics_records_independent_facts_and_keeps_exact_money() -> None:
    booking_id, car_id, trip_id, zone_id, payment_id = (str(uuid4()) for _ in range(5))
    moment = datetime(2020, 11, 18, 12, 0, tzinfo=UTC)
    start, end = moment - timedelta(minutes=6), moment - timedelta(minutes=2)
    payment = event(
        moment,
        trip_id=trip_id,
        payment_event_id=payment_id,
        amount_kopecks=9_223_372_036_854_775_807,
    )
    penny = event(
        moment,
        trip_id=str(uuid4()),
        payment_event_id=str(uuid4()),
        amount_kopecks=1,
    )
    duplicate = payment | {
        "data": {
            "trip_id": str(uuid4()),
            "payment_event_id": str(uuid4()),
            "amount_kopecks": 5,
        },
    }
    same_trip = event(
        moment,
        trip_id=trip_id,
        payment_event_id=str(uuid4()),
        amount_kopecks=7,
    )
    same_payment = event(
        moment,
        trip_id=str(uuid4()),
        payment_event_id=payment_id,
        amount_kopecks=9,
    )
    finished = event(
        moment,
        trip_id=trip_id,
        booking_id=booking_id,
        car_id=car_id,
        car_version=3,
        occupied=False,
        started_at=start.isoformat(),
        ended_at=end.isoformat(),
        finish_zone_id=zone_id,
        total_kopecks=9_223_372_036_854_775_807,
    )
    booking = event(
        start,
        booking_id=booking_id,
        car_id=car_id,
        car_version=1,
        occupied=True,
        pickup_district=None,
        expires_at=(start + timedelta(minutes=10)).isoformat(),
    )
    ignored = event(
        start,
        booking_id=booking_id,
        car_id=car_id,
        trip_id=trip_id,
        mode="waiting",
    )

    async def exercise() -> None:
        async with await broker_connect() as broker:
            js = broker.jetstream(timeout=2)
            config = (await js.consumer_info(STREAM, DURABLE)).config
            assert config.durable_name == DURABLE
            assert config.ack_policy == "explicit"
            await publish(js, PAYMENT, payment)
            await eventually(lambda: processed(analytics, payment))
            assert grafana.execute(
                "SELECT count(*) FROM trip_facts WHERE trip_id = %s",
                (trip_id,),
            ).fetchone() == (0,)
            await publish(js, PAYMENT, duplicate)
            await publish(js, PAYMENT, same_trip)
            await publish(js, PAYMENT, same_payment)
            await publish(js, PAYMENT, penny)
            await publish(js, "rental.v1.trip.finished", finished)
            await publish(js, "rental.v1.booking.created", booking)
            await publish(js, "rental.v1.trip.mode_changed", ignored)
            await eventually(
                lambda: all(
                    processed(analytics, item)
                    for item in (
                        same_trip,
                        same_payment,
                        penny,
                        finished,
                        booking,
                        ignored,
                    )
                ),
            )
            assert grafana.execute(
                "SELECT trip_id::text, paid_at, amount_kopecks FROM payment_facts "
                "WHERE trip_id = %s OR payment_event_id = %s",
                (trip_id, payment_id),
            ).fetchall() == [(trip_id, moment, 9_223_372_036_854_775_807)]
            assert grafana.execute(
                "SELECT booking_id::text, car_id::text, started_at, ended_at, "
                "finish_zone_id::text, total_kopecks FROM trip_facts WHERE trip_id = "
                "%s",
                (trip_id,),
            ).fetchone() == (
                booking_id,
                car_id,
                start,
                end,
                zone_id,
                9_223_372_036_854_775_807,
            )
            assert grafana.execute(
                "SELECT car_id::text, created_at, pickup_district FROM booking_facts "
                "WHERE booking_id = %s",
                (booking_id,),
            ).fetchone() == (car_id, start, None)
            check_business_dashboard(car_id, end, moment)

    with (
        postgres("analytics", "analytics") as analytics,
        postgres("grafana", "analytics") as grafana,
    ):
        asyncio.run(exercise())


def test_analytics_retries_rolled_back_fact_and_terminates_invalid_payment() -> None:
    trip_id = str(uuid4())
    payment = event(
        datetime.now(UTC),
        trip_id=trip_id,
        payment_event_id=str(uuid4()),
        amount_kopecks=17,
    )
    invalid = event(
        datetime.now(UTC),
        trip_id=str(uuid4()),
        payment_event_id=str(uuid4()),
        amount_kopecks="17",
    )

    async def exercise() -> None:
        async with await broker_connect() as broker:
            js = broker.jetstream(timeout=2)
            before = await js.consumer_info(STREAM, DURABLE)
            connection.execute(
                sql.SQL(
                    "ALTER TABLE payment_facts ADD CONSTRAINT reject_probe "
                    "CHECK (trip_id <> {}) NOT VALID"
                ).format(sql.Literal(trip_id)),
            )
            try:
                sent = await publish(js, PAYMENT, payment)
                await wait_for_consumer(
                    js,
                    lambda state: (
                        state.delivered is not None
                        and before.delivered is not None
                        and state.delivered.consumer_seq
                        > before.delivered.consumer_seq + 1
                    ),
                )
                assert not processed(connection, payment)
            finally:
                connection.execute(
                    "ALTER TABLE payment_facts DROP CONSTRAINT reject_probe",
                )

            await wait_for_consumer(
                js,
                lambda state: (
                    state.ack_floor is not None
                    and state.ack_floor.stream_seq >= sent.seq
                ),
            )
            assert processed(connection, payment)
            rejected = await publish(js, PAYMENT, invalid)
            await wait_for_consumer(
                js,
                lambda state: (
                    state.ack_floor is not None
                    and state.ack_floor.stream_seq >= rejected.seq
                ),
            )
            assert not processed(connection, invalid)
            assert connection.execute(
                "SELECT amount_kopecks FROM payment_facts WHERE trip_id = %s",
                (trip_id,),
            ).fetchone() == (17,)

    with postgres("analytics", "analytics") as connection:
        connection.autocommit = True
        asyncio.run(exercise())


def test_analytics_nats_identity_is_limited_to_its_consumer() -> None:
    async def exercise() -> None:
        errors = []

        async def report(error: Exception) -> None:
            errors.append(str(error))

        async with await nats.connect(
            "nats://nats:4222",
            user="analytics",
            password=os.environ["NATS_ANALYTICS_PASSWORD"],
            inbox_prefix=b"_INBOX.analytics",
            error_cb=report,
            allow_reconnect=False,
            max_reconnect_attempts=1,
            connect_timeout=1,
        ) as broker:
            assert (
                await broker.jetstream(timeout=2).consumer_info(STREAM, DURABLE)
            ).name == DURABLE
            blocked = (
                PAYMENT,
                "$JS.API.CONSUMER.DELETE.RENTAL_EVENTS.analytics-v1",
                "$JS.API.CONSUMER.INFO.RENTAL_EVENTS.fleet-v1",
            )
            for subject in blocked:
                await broker.publish(subject, b"")
            await broker.subscribe("iot.v1.telemetry.latest")
            await broker.flush()
            await eventually(lambda: len(errors) >= len(blocked) + 1)
            for subject in (*blocked, "iot.v1.telemetry.latest"):
                assert any(
                    "permissions violation" in message and subject.lower() in message
                    for message in errors
                ), errors

    asyncio.run(exercise())


def test_grafana_role_reads_facts_without_access_to_receipts_or_writes() -> None:
    with postgres("grafana", "analytics") as connection:
        connection.autocommit = True
        for table in ("booking_facts", "trip_facts", "payment_facts"):
            connection.execute(
                sql.SQL("SELECT count(*) FROM {}").format(sql.Identifier(table))
            ).fetchone()
            with pytest.raises(psycopg.errors.InsufficientPrivilege):
                connection.execute(
                    sql.SQL("DELETE FROM {} WHERE false").format(sql.Identifier(table))
                )
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            connection.execute("SELECT count(*) FROM processed_events")


def test_observability_collects_five_services_and_correlates_a_gateway_request(
    edge: httpx.Client,
    driver: tuple[dict[str, Any], dict[str, str]],
) -> None:
    for service in SERVICES:
        response = httpx.get(f"http://{service}:8000/health", timeout=3)
        assert response.raise_for_status().json() == {"status": "ok"}, service

    def targets_healthy() -> bool:
        data = (
            httpx.get("http://prometheus:9090/api/v1/targets", timeout=3)
            .raise_for_status()
            .json()
        )
        targets = {
            entry["labels"]["service"]: entry["health"]
            for entry in data["data"]["activeTargets"]
        }
        return targets == dict.fromkeys(SERVICES, "up")

    wait_for(targets_healthy)
    _, client = driver
    request_id = (
        edge.get("/zones", headers=client).raise_for_status().headers["X-Request-ID"]
    )

    assert_loki_trace(request_id, {"auth-gw", "fleet"})
    response = httpx.get("http://loki:3100/loki/api/v1/label/service/values", timeout=3)
    assert {"nats", "nginx", "auth-gw", "fleet"} <= set(
        response.raise_for_status().json()["data"],
    )
    with grafana_client() as grafana:
        dashboard = (
            grafana.get("/api/dashboards/uid/service-metrics")
            .raise_for_status()
            .json()["dashboard"]
        )
        assert dashboard["panels"][0]["targets"][0]["expr"] == "up"
        for uid in ("prometheus", "loki", "analytics"):
            assert (
                grafana.get(f"/api/datasources/uid/{uid}/health")
                .raise_for_status()
                .json()["status"]
                == "OK"
            )


def test_live_rental_is_projected_after_payment(
    edge: httpx.Client,
    operator: dict[str, str],
) -> None:
    before = active_rentals()
    assert set(before) == {"booking", "trip"}
    client = verified_driver(edge, operator)
    booking = make_booking(edge, client)
    assert active_rentals() == before | {"booking": before["booking"] + 1}
    trip = (
        post(edge, f"/bookings/{booking['booking_id']}/start", client)
        .raise_for_status()
        .json()
    )
    trip_id = trip["trip_id"]
    assert active_rentals() == before | {"trip": before["trip"] + 1}
    response = post(edge, f"/trips/{trip_id}/finish", client).raise_for_status()
    finished = response.json()
    assert active_rentals() == before
    request_id = response.headers["X-Request-ID"]
    payment = {
        "event_id": str(uuid4()),
        "trip_id": trip_id,
        "amount_kopecks": finished["total_kopecks"],
        "status": "succeeded",
    }
    assert edge.post(
        "/payments/webhook",
        headers=operator,
        json=payment,
    ).raise_for_status().json() == {"status": "ok"}
    with postgres("grafana", "analytics") as connection:
        wait_for(
            lambda: (
                connection.execute(
                    "SELECT amount_kopecks FROM payment_facts WHERE trip_id = %s",
                    (trip_id,),
                ).fetchone()
                == (payment["amount_kopecks"],)
            ),
        )
        assert connection.execute(
            "SELECT car_id::text FROM trip_facts WHERE trip_id = %s",
            (trip_id,),
        ).fetchone() == (CAR,)
    assert_loki_trace(request_id, {"auth-gw", "rental", "analytics"})


def event(occurred_at: datetime, **data: object) -> dict[str, Any]:
    return {
        "event_id": str(uuid4()),
        "request_id": str(uuid4()),
        "occurred_at": occurred_at.isoformat(),
        "data": data,
    }


async def publish(js: JetStreamContext, subject: str, item: dict[str, Any]) -> PubAck:
    return await js.publish(subject, json.dumps(item).encode())


def processed(connection: Connection[tuple[Any, ...]], item: dict[str, Any]) -> bool:
    return (
        connection.execute(
            "SELECT 1 FROM processed_events WHERE event_id = %s",
            (item["event_id"],),
        ).fetchone()
        is not None
    )


def wait_for(condition: Callable[[], object]) -> None:
    deadline = time.monotonic() + 30
    while not condition():
        assert time.monotonic() < deadline, condition.__name__
        time.sleep(0.5)


def grafana_client() -> httpx.Client:
    return httpx.Client(
        base_url="http://nginx/grafana",
        auth=("admin", os.environ["GRAFANA_ADMIN_PASSWORD"]),
        timeout=10,
    )


def check_business_dashboard(car_id: str, end: datetime, paid_at: datetime) -> None:
    with grafana_client() as grafana:
        dashboard = (
            grafana.get("/api/dashboards/uid/rental-analytics")
            .raise_for_status()
            .json()["dashboard"]
        )
        queries = [
            panel["targets"][0] | {"refId": str(panel["id"])}
            for panel in dashboard["panels"]
        ]
        payload = {
            "from": str(int((end - timedelta(seconds=60)).timestamp() * 1000)),
            "to": str(int((paid_at + timedelta(seconds=1)).timestamp() * 1000)),
            "queries": queries,
        }
        result = (
            grafana.post("/api/ds/query", json=payload)
            .raise_for_status()
            .json()["results"]
        )
        values = {
            panel["id"]: result[str(panel["id"])]["frames"][0]["data"]["values"]
            for panel in dashboard["panels"]
        }
        assert values[1] == [[1]]
        assert values[2] == [["92233720368547758.08"]]
        assert values[3] == [[car_id], [60]]
        assert values[4] == []
        payload["from"] = str(int((end - timedelta(minutes=5)).timestamp() * 1000))
        result = (
            grafana.post("/api/ds/query", json=payload)
            .raise_for_status()
            .json()["results"]
        )
        assert result["4"]["frames"][0]["data"]["values"] == [["Без района"], [1]]


async def wait_for_consumer(
    js: JetStreamContext,
    condition: Callable[[ConsumerInfo], object],
) -> ConsumerInfo:
    deadline = time.monotonic() + 10
    state: ConsumerInfo | None = None
    while time.monotonic() < deadline:
        state = await js.consumer_info(STREAM, DURABLE)
        if condition(state):
            return state
        await asyncio.sleep(0.1)
    raise AssertionError(state)


def assert_loki_trace(request_id: str, services: set[str]) -> None:
    def logged_services() -> bool:
        response = httpx.get(
            "http://loki:3100/loki/api/v1/query_range",
            params={"query": f'{{service=~".+"}} | json | request_id="{request_id}"'},
            timeout=3,
        )
        if response.status_code == 503:
            return False
        streams = response.raise_for_status().json()["data"]["result"]
        return services <= {stream["stream"]["service"] for stream in streams}

    wait_for(logged_services)


def active_rentals() -> dict[str, float]:
    response = httpx.get("http://rental:8000/metrics", timeout=3).raise_for_status()
    return {
        sample.labels["stage"]: sample.value
        for metric in text_string_to_metric_families(response.text)
        if metric.name == "rental_active_rentals"
        for sample in metric.samples
    }
