import asyncio
import json
import sys
import time
from typing import Any
from uuid import uuid4

import httpx

from tests.integration.test_analytics import STREAM, wait_for_consumer
from tests.integration.test_auth_gateway import operator_headers, pace_edge_requests
from tests.integration.test_infrastructure import broker_connect, postgres
from tests.integration.test_rental import make_booking, post, verified_driver


async def during_outage() -> dict[str, Any]:
    async with await broker_connect() as broker:
        js = broker.jetstream(timeout=2)
        baseline = await wait_for_consumer(
            js,
            lambda state: state.num_pending == state.num_ack_pending == 0,
        )
        started = time.monotonic()
        with httpx.Client(
            base_url="http://nginx/api/v1/",
            timeout=5,
            event_hooks={"request": [pace_edge_requests]},
        ) as edge:
            operator = operator_headers(edge)
            client = verified_driver(edge, operator)
            booking_id = make_booking(edge, client)["booking_id"]
            trip = (
                post(edge, f"/bookings/{booking_id}/start", client)
                .raise_for_status()
                .json()
            )
            assert trip["status"] == "driving"
            trip_id = trip["trip_id"]
            finished = (
                post(edge, f"/trips/{trip_id}/finish", client).raise_for_status().json()
            )
            assert finished["status"] == "finished"
            amount = finished["total_kopecks"]
            payment_id = str(uuid4())
            payment = {
                "event_id": payment_id,
                "trip_id": trip_id,
                "amount_kopecks": amount,
                "status": "succeeded",
            }
            assert (
                await asyncio.to_thread(
                    edge.post,
                    "/payments/webhook",
                    headers=operator,
                    json=payment,
                )
            ).raise_for_status().json() == {"status": "ok"}
        workflow_seconds = time.monotonic() - started

        state = await wait_for_consumer(js, lambda state: state.num_pending == 4)
        assert baseline.ack_floor is not None
        assert state.ack_floor is not None
        first_seq = baseline.ack_floor.stream_seq + 1
        assert state.ack_floor.stream_seq == first_seq - 1
        assert state.num_ack_pending == 0
        subjects = {
            "rental.v1.booking.created": ("booking_id", booking_id),
            "rental.v1.trip.started": ("trip_id", trip_id),
            "rental.v1.trip.finished": ("trip_id", trip_id),
            "rental.v1.payment.succeeded": ("payment_event_id", payment_id),
        }
        event_ids = []
        last_seq = first_seq + len(subjects) - 1
        for sequence in range(first_seq, last_seq + 1):
            message = await js.get_msg(STREAM, seq=sequence)
            assert message.subject is not None
            assert message.data is not None
            field, value = subjects.pop(message.subject)
            event = json.loads(message.data)
            assert event["data"][field] == value
            event_ids.append(event["event_id"])

        with postgres("grafana", "analytics") as db:
            assert (
                db.execute(
                    "SELECT 1 FROM trip_facts WHERE trip_id = %s",
                    (trip_id,),
                ).fetchone()
                is None
            )

        return {
            "booking_id": booking_id,
            "trip_id": trip_id,
            "payment_event_id": payment_id,
            "amount_kopecks": amount,
            "pending": state.num_pending,
            "last_sequence": last_seq,
            "event_ids": event_ids,
            "workflow_seconds": round(workflow_seconds, 3),
        }


async def after_restart(evidence: dict[str, Any]) -> None:
    started = time.monotonic()
    async with await broker_connect() as broker:
        js = broker.jetstream(timeout=2)
        state = await wait_for_consumer(
            js,
            lambda state: (
                state.ack_floor is not None
                and state.ack_floor.stream_seq >= evidence["last_sequence"]
                and state.num_pending == state.num_ack_pending == 0
            ),
        )
    with postgres("analytics", "analytics") as db:
        assert db.execute(
            "SELECT count(*) FROM processed_events WHERE event_id = ANY(%s::uuid[])",
            (evidence["event_ids"],),
        ).fetchone() == (len(evidence["event_ids"]),)
        assert db.execute(
            """
            SELECT b.booking_id::text, t.trip_id::text, p.payment_event_id::text,
                   t.total_kopecks, p.amount_kopecks
            FROM booking_facts b JOIN trip_facts t USING (booking_id)
            JOIN payment_facts p USING (trip_id)
            WHERE t.trip_id = %s
            """,
            (evidence["trip_id"],),
        ).fetchall() == [
            (
                evidence["booking_id"],
                evidence["trip_id"],
                evidence["payment_event_id"],
                evidence["amount_kopecks"],
                evidence["amount_kopecks"],
            ),
        ]
    print(  # noqa: T201
        f"replay events={len(evidence['event_ids'])} pending={state.num_pending} "
        f"observed_after_probe_s={time.monotonic() - started:.3f}",
    )


if __name__ == "__main__":
    if sys.argv[1] == "outage":
        print(json.dumps(asyncio.run(during_outage())))  # noqa: T201
    elif sys.argv[1] == "replay":
        asyncio.run(after_restart(json.loads(sys.argv[2])))
    else:
        raise SystemExit("Expected outage or replay")
