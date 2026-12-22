from collections.abc import Sequence
from datetime import UTC, datetime
from typing import Any
from uuid import UUID, uuid4

from psycopg.errors import UniqueViolation
from psycopg.types.json import Jsonb
from sqlalchemy import Connection, Engine, MappingResult, Row, RowMapping
from sqlalchemy.exc import IntegrityError

from .domain import COMMAND_BUDGET, ApiError, Attempt, Operation, Reply, fare, utc_json

TRIP_SELECT = """
    SELECT t.*, b.car_id, b.drive_kopecks_per_min, b.wait_kopecks_per_min,
           p.status AS payment_status
    FROM trips t JOIN bookings b USING (booking_id) LEFT JOIN payments p USING (trip_id)
"""


class RentalStore:
    def __init__(self, engine: Engine) -> None:
        self.engine = engine

    def replay(self, operation: Operation) -> Reply | None:
        with self.engine.connect() as db:
            return saved_reply(load_operation(db, operation))

    def book(
        self,
        operation: Operation,
        car_id: UUID,
        terms: dict[str, Any] | None,
    ) -> tuple[Reply, bool]:
        while True:
            self.expire_related(operation.user_id, car_id, operation.request_id)
            with self.engine.begin() as db:
                reserved = db.exec_driver_sql(
                    """
                    INSERT INTO request_operations
                        (user_id, method, path, idempotency_key, request_body)
                    VALUES (%(user_id)s, 'POST', %(path)s, %(key)s, %(body)s)
                    ON CONFLICT DO NOTHING
                    """,
                    operation_values(operation),
                )
                if not reserved.rowcount:
                    saved = saved_reply(load_operation(db, operation))
                    if saved is None:
                        raise ApiError("idempotency_conflict")
                    return saved, False
                if not self.booking_can_proceed(db, operation.user_id, car_id, terms):
                    db.rollback()
                    continue
                if terms is None:
                    raise ApiError("car_unavailable")
                booking = self.insert_booking(db, operation.user_id, car_id, terms)
                if booking is None:
                    db.rollback()
                    continue
                reply = Reply(201, booking_json(booking))
                record_reply(db, operation, reply)
                emit(
                    db,
                    "booking.created",
                    operation.request_id,
                    booking["created_at"],
                    booking,
                    occupied=True,
                    expires_at=reply.body["expires_at"],
                    pickup_district=booking["pickup_district"],
                )
                return reply, True

    def booking_can_proceed(
        self,
        db: Connection,
        user_id: UUID,
        car_id: UUID,
        terms: dict[str, Any] | None,
    ) -> bool:
        slots = query(
            db,
            """
            SELECT a.*, b.status, b.expires_at, clock_timestamp() AS observed
            FROM active_rentals a JOIN bookings b USING (booking_id)
            WHERE a.user_id = %(user_id)s OR a.car_id = %(car_id)s
            """,
            user_id=user_id,
            car_id=car_id,
        ).all()
        if any(
            row.status == "active" and row.expires_at <= row.observed for row in slots
        ):
            return False
        if any(row.user_id == user_id for row in slots):
            raise ApiError("client_busy")
        if slots or (terms is not None and not terms["enabled"]):
            raise ApiError("car_unavailable")
        return True

    def insert_booking(
        self,
        db: Connection,
        user_id: UUID,
        car_id: UUID,
        terms: dict[str, Any],
    ) -> RowMapping | None:
        booking_id = uuid4()
        now = db_now(db)
        result = query(
            db,
            """
            INSERT INTO bookings (
                booking_id, user_id, car_id, status, created_at, expires_at,
                pickup_district, tariff_id, drive_kopecks_per_min, wait_kopecks_per_min
            ) VALUES (
                %(booking_id)s, %(user_id)s, %(car_id)s, 'active', %(now)s,
                %(now)s + interval '10 minutes', %(pickup_district)s,
                %(tariff_id)s, %(drive_kopecks_per_min)s, %(wait_kopecks_per_min)s
            ) RETURNING *
            """,
            booking_id=booking_id,
            user_id=user_id,
            car_id=car_id,
            now=now,
            pickup_district=terms["pickup_district"],
            **terms["tariff"],
        ).one()
        slot = db.exec_driver_sql(
            """
            INSERT INTO active_rentals (booking_id, user_id, car_id) VALUES (%s, %s, %s)
            ON CONFLICT DO NOTHING
            """,
            (booking_id, user_id, car_id),
        )
        return result if slot.rowcount else None

    def booking(
        self,
        user_id: UUID,
        booking_id: UUID,
        request_id: UUID,
    ) -> dict[str, Any]:
        with self.engine.begin() as db:
            booking = load_booking(db, user_id, booking_id)
            expire_booking(db, booking, db_now(db), request_id)
            return booking_json(booking)

    def active(self, user_id: UUID, request_id: UUID) -> dict[str, Any]:
        with self.engine.begin() as db:
            current = query(
                db,
                """
                SELECT b.* FROM bookings b JOIN active_rentals a USING (booking_id)
                WHERE a.user_id = %(user_id)s FOR UPDATE OF b
                """,
                user_id=user_id,
            ).one_or_none()
            if current:
                booking = dict(current)
                now = db_now(db)
                expire_booking(db, booking, now, request_id)
                if booking_is_active(booking, now):
                    return {"booking": booking_json(booking), "trip": None}
                if booking["status"] == "used":
                    trip = query(
                        db,
                        TRIP_SELECT + " WHERE t.booking_id = %(booking_id)s",
                        booking_id=booking["booking_id"],
                    ).one()
                    if trip["status"] != "finished":
                        return {"booking": None, "trip": trip_json(trip)}
            return {"booking": None, "trip": None}

    def cancel(self, operation: Operation, booking_id: UUID) -> Reply:
        with self.engine.begin() as db:
            booking = load_booking(db, operation.user_id, booking_id)
            if reply := saved_reply(load_operation(db, operation)):
                return reply
            now = db_now(db)
            expire_booking(db, booking, now, operation.request_id)
            if not booking_is_active(booking, now):
                return Reply(409, {"code": "booking_inactive"})
            release_booking(db, booking, "cancelled", now, operation.request_id)
            reply = Reply(200, booking_json(booking))
            insert_operation(db, operation, reply=reply)
            return reply

    def expire_related(self, user_id: UUID, car_id: UUID, request_id: UUID) -> None:
        with self.engine.begin() as db:
            rows = query(
                db,
                """
                SELECT b.* FROM bookings b JOIN active_rentals a USING (booking_id)
                WHERE (a.user_id = %(user_id)s OR a.car_id = %(car_id)s)
                    AND b.status = 'active' AND b.expires_at <= clock_timestamp()
                ORDER BY b.booking_id FOR UPDATE OF b
                """,
                user_id=user_id,
                car_id=car_id,
            ).all()
            for row in rows:
                expire_booking(db, dict(row), db_now(db), request_id)

    def expire_due(self, booking_id: UUID | None = None) -> None:
        with self.engine.begin() as db:
            rows = query(
                db,
                """
                SELECT * FROM bookings
                WHERE status = 'active' AND expires_at <= clock_timestamp()
                    AND (%(booking_id)s::uuid IS NULL OR booking_id = %(booking_id)s)
                ORDER BY booking_id FOR UPDATE SKIP LOCKED
                """,
                booking_id=booking_id,
            ).all()
            for row in rows:
                expire_booking(db, dict(row), db_now(db), uuid4())

    def prepare_start(
        self,
        operation: Operation,
        booking_id: UUID,
        deadline: datetime,
    ) -> Attempt | Reply:
        with self.engine.begin() as db:
            booking = load_booking(db, operation.user_id, booking_id)
            previous = load_operation(db, operation)
            now = db_now(db)
            expire_booking(db, booking, now, operation.request_id)
            if reply := saved_reply(previous):
                return reply
            if not booking_is_active(booking, now):
                return Reply(409, {"code": "booking_inactive"})
            if previous:
                return Attempt(previous["command_body"], deadline)
            require_no_command(db, operation.user_id, operation.path)
            return prepare_command(
                db,
                operation,
                booking["car_id"],
                "unlock",
                booking["expires_at"],
                deadline,
                None,
            )

    def complete_start(
        self,
        operation: Operation,
        booking_id: UUID,
        confirmation: dict[str, Any],
    ) -> Reply:
        with self.engine.begin() as db:
            booking = load_booking(db, operation.user_id, booking_id)
            previous = load_operation(db, operation)
            if (reply := saved_reply(previous)) is not None:
                return reply
            now = db_now(db)
            expire_booking(db, booking, now, operation.request_id)
            if not booking_is_active(booking, now):
                return Reply(409, {"code": "booking_inactive"})
            if confirmation["result"] == "rejected":
                return reject_command(db, operation)
            trip_id = uuid4()
            db.exec_driver_sql(
                "UPDATE bookings SET status = 'used' WHERE booking_id = %s",
                (booking_id,),
            )
            db.exec_driver_sql(
                """
                INSERT INTO trips (trip_id, booking_id, status, started_at)
                VALUES (%s, %s, 'driving', %s)
                """,
                (trip_id, booking_id, now),
            )
            open_segment(db, trip_id, 1, "driving", now)
            trip = load_trip(db, operation.user_id, trip_id)
            reply = Reply(201, trip_json(trip))
            record_reply(db, operation, reply)
            emit(db, "trip.started", operation.request_id, now, trip, occupied=True)
            return reply

    def trip(self, user_id: UUID, trip_id: UUID) -> dict[str, Any]:
        with self.engine.connect() as db:
            return trip_json(load_trip(db, user_id, trip_id))

    def history(self, user_id: UUID) -> dict[str, Any]:
        with self.engine.connect() as db:
            trips = query(
                db,
                TRIP_SELECT
                + """
                WHERE b.user_id = %(user_id)s AND t.status = 'finished'
                ORDER BY t.ended_at DESC, t.trip_id
                """,
                user_id=user_id,
            ).all()
            return {"items": [trip_json(trip) for trip in trips]}

    def change_mode(self, operation: Operation, trip_id: UUID, target: str) -> Reply:
        with self.engine.begin() as db:
            trip = load_trip(db, operation.user_id, trip_id, lock=True)
            if reply := saved_reply(load_operation(db, operation)):
                return reply
            require_no_command(db, operation.user_id, f"/trips/{trip_id}/finish")
            if trip["status"] == target or trip["status"] == "finished":
                raise ApiError("invalid_trip_state")
            now = db_now(db)
            segment = open_trip_segment(db, trip_id)
            close_segment(db, trip_id, segment["segment_no"], now)
            open_segment(db, trip_id, segment["segment_no"] + 1, target, now)
            db.exec_driver_sql(
                "UPDATE trips SET status = %s WHERE trip_id = %s",
                (target, trip_id),
            )
            reply = Reply(200, trip_json(dict(trip) | {"status": target}))
            insert_operation(db, operation, reply=reply)
            emit(db, "trip.mode_changed", operation.request_id, now, trip, mode=target)
            return reply

    def prepare_finish(
        self,
        operation: Operation,
        trip_id: UUID,
        zone_id: UUID | None = None,
        deadline: datetime | None = None,
    ) -> Attempt | Reply | UUID:
        with self.engine.begin() as db:
            trip = load_trip(db, operation.user_id, trip_id, lock=True)
            previous = load_operation(db, operation)
            if (reply := saved_reply(previous)) is not None:
                return reply
            if trip["status"] == "finished":
                raise ApiError("invalid_trip_state")
            if previous:
                return Attempt(
                    previous["command_body"],
                    deadline or datetime.now(UTC) + COMMAND_BUDGET,
                )
            require_no_command(db, operation.user_id, operation.path)
            if zone_id is None:
                car_id: UUID = trip["car_id"]
                return car_id
            if deadline is None:
                raise ValueError("A finish command requires a deadline")
            return prepare_command(
                db,
                operation,
                trip["car_id"],
                "lock",
                deadline,
                deadline,
                zone_id,
            )

    def complete_finish(
        self,
        operation: Operation,
        trip_id: UUID,
        confirmation: dict[str, Any],
    ) -> Reply:
        with self.engine.begin() as db:
            trip = load_trip(db, operation.user_id, trip_id, lock=True)
            previous = load_operation(db, operation)
            if (reply := saved_reply(previous)) is not None:
                return reply
            if previous is None:
                raise ApiError("invalid_trip_state")
            now = db_now(db)
            segment = open_trip_segment(db, trip_id)
            confirmed_at = datetime.fromisoformat(confirmation["confirmed_at"])
            valid_until = datetime.fromisoformat(
                previous["command_body"]["valid_until"],
            )
            if (
                confirmation["result"] == "rejected"
                or not segment["started_at"] <= confirmed_at <= now
                or confirmed_at >= valid_until
            ):
                return reject_command(db, operation)
            zone_id = previous["finish_zone_id"]
            close_segment(db, trip_id, segment["segment_no"], confirmed_at)
            segments = db.exec_driver_sql(
                "SELECT mode, started_at, ended_at FROM trip_segments WHERE trip_id = "
                "%s",
                (trip_id,),
            ).all()
            total = fare(
                segments,
                int(trip["drive_kopecks_per_min"]),
                int(trip["wait_kopecks_per_min"]),
            )
            db.exec_driver_sql(
                """
                UPDATE trips SET status = 'finished', ended_at = %s, total_kopecks = %s,
                                 finish_zone_id = %s WHERE trip_id = %s
                """,
                (confirmed_at, total, zone_id, trip_id),
            )
            db.exec_driver_sql(
                "INSERT INTO payments (trip_id, status, amount_kopecks) VALUES (%s, "
                "'pending', %s)",
                (trip_id, total),
            )
            delete_slot(db, trip["booking_id"])
            reply = Reply(200, trip_json(load_trip(db, operation.user_id, trip_id)))
            record_reply(db, operation, reply)
            emit(
                db,
                "trip.finished",
                operation.request_id,
                now,
                trip,
                occupied=False,
                started_at=reply.body["started_at"],
                ended_at=reply.body["ended_at"],
                finish_zone_id=str(zone_id),
                total_kopecks=total,
            )
            return reply

    def pay(
        self,
        request_id: UUID,
        event_id: UUID,
        trip_id: UUID,
        amount: int,
    ) -> dict[str, Any]:
        try:
            with self.engine.begin() as db:
                payment = query(
                    db,
                    "SELECT * FROM payments WHERE trip_id = %(trip_id)s FOR UPDATE",
                    trip_id=trip_id,
                ).one_or_none()
                if payment_replayed(db, event_id, trip_id, amount):
                    return {"status": "ok"}
                if not payment or payment["status"] != "pending":
                    raise ApiError("payment_not_pending")
                if payment["amount_kopecks"] != amount:
                    raise ApiError("payment_amount_mismatch")
                now = db_now(db)
                db.exec_driver_sql(
                    """
                    UPDATE payments SET status = 'paid', payment_event_id = %s, paid_at
                        = %s
                    WHERE trip_id = %s
                    """,
                    (event_id, now, trip_id),
                )
                emit(
                    db,
                    "payment.succeeded",
                    request_id,
                    now,
                    {"trip_id": trip_id},
                    payment_event_id=str(event_id),
                    amount_kopecks=amount,
                )
        except IntegrityError as error:
            if not isinstance(error.orig, UniqueViolation) or (
                error.orig.diag.constraint_name != "payments_payment_event_id_key"
            ):
                raise
            with self.engine.connect() as db:
                if not payment_replayed(db, event_id, trip_id, amount):
                    raise
        return {"status": "ok"}

    def unpublished(self) -> Sequence[Row[UUID, str, dict[str, Any]]]:
        with self.engine.connect() as db:
            return db.exec_driver_sql(
                """
                SELECT event_id, subject, body FROM outbox_events WHERE published_at IS
                    NULL
                ORDER BY occurred_at, event_id LIMIT 50
                """,
            ).all()

    def published(self, event_id: UUID) -> None:
        with self.engine.begin() as db:
            db.exec_driver_sql(
                """
                UPDATE outbox_events SET published_at = clock_timestamp()
                WHERE event_id = %s AND published_at IS NULL
                """,
                (event_id,),
            )

    def active_counts(self) -> tuple[int, int]:
        with self.engine.connect() as db:
            bookings, trips = db.exec_driver_sql("""
                SELECT
                    (SELECT count(*) FROM bookings
                     WHERE status = 'active' AND expires_at > statement_timestamp()),
                    (SELECT count(*) FROM trips WHERE status IN ('driving', 'waiting'))
            """).one()
        return bookings, trips


def query(db: Connection, sql: str, **values: object) -> MappingResult:
    return db.exec_driver_sql(sql, values).mappings()


def db_now(db: Connection) -> datetime:
    now: datetime = db.exec_driver_sql("SELECT clock_timestamp()").scalar_one()
    return now


def operation_values(operation: Operation) -> dict[str, Any]:
    return {
        "user_id": operation.user_id,
        "path": operation.path,
        "key": operation.key,
        "body": Jsonb(operation.body),
    }


def load_operation(db: Connection, operation: Operation) -> RowMapping | None:
    row = query(
        db,
        """
        SELECT * FROM request_operations
        WHERE user_id = %(user_id)s AND method = 'POST' AND path = %(path)s
          AND idempotency_key = %(key)s
        """,
        **operation_values(operation),
    ).one_or_none()
    if row and row["request_body"] != operation.body:
        raise ApiError("idempotency_conflict")
    return row


def saved_reply(row: RowMapping | None) -> Reply | None:
    if row and row["response_status"] is not None:
        return Reply(row["response_status"], row["response_body"])
    return None


def record_reply(db: Connection, operation: Operation, reply: Reply) -> None:
    db.exec_driver_sql(
        """
        UPDATE request_operations
        SET response_status = %(status)s, response_body = %(response)s
        WHERE user_id = %(user_id)s AND method = 'POST' AND path = %(path)s
          AND idempotency_key = %(key)s
        """,
        operation_values(operation)
        | {"status": reply.status, "response": Jsonb(reply.body)},
    )


def insert_operation(
    db: Connection,
    operation: Operation,
    *,
    reply: Reply | None = None,
    command: dict[str, Any] | None = None,
    zone_id: UUID | None = None,
) -> None:
    db.exec_driver_sql(
        """
        INSERT INTO request_operations (
            user_id, method, path, idempotency_key, request_body, response_status,
            response_body, command_id, command_body, finish_zone_id
        ) VALUES (
            %(user_id)s, 'POST', %(path)s, %(key)s, %(body)s, %(status)s,
            %(response)s, %(command_id)s, %(command)s, %(zone_id)s
        )
        """,
        operation_values(operation)
        | {
            "status": reply.status if reply else None,
            "response": Jsonb(reply.body) if reply else None,
            "command_id": command["command_id"] if command else None,
            "command": Jsonb(command) if command else None,
            "zone_id": zone_id,
        },
    )


def require_no_command(db: Connection, user_id: UUID, path: str) -> None:
    row = query(
        db,
        """
        SELECT 1 FROM request_operations WHERE user_id = %(user_id)s AND method = 'POST'
          AND path = %(path)s AND command_id IS NOT NULL AND response_status IS NULL
        LIMIT 1
        """,
        user_id=user_id,
        path=path,
    ).one_or_none()
    if row:
        raise ApiError("operation_in_progress")


def prepare_command(
    db: Connection,
    operation: Operation,
    car_id: UUID,
    action: str,
    valid_until: datetime,
    deadline: datetime,
    zone_id: UUID | None,
) -> Attempt:
    command = {
        "command_id": str(uuid4()),
        "request_id": str(operation.request_id),
        "car_id": str(car_id),
        "action": action,
        "valid_until": utc_json(valid_until),
    }
    insert_operation(db, operation, command=command, zone_id=zone_id)
    if datetime.now(UTC) >= deadline:
        raise ApiError("vehicle_timeout")
    return Attempt(command, deadline)


def reject_command(db: Connection, operation: Operation) -> Reply:
    reply = Reply(409, {"code": "vehicle_rejected"})
    record_reply(db, operation, reply)
    return reply


def load_booking(db: Connection, user_id: UUID, booking_id: UUID) -> dict[str, Any]:
    row = query(
        db,
        "SELECT * FROM bookings WHERE booking_id = %(booking_id)s AND user_id = "
        "%(user_id)s FOR UPDATE",
        user_id=user_id,
        booking_id=booking_id,
    ).one_or_none()
    if row is None:
        raise ApiError("not_found")
    return dict(row)


def booking_json(booking: RowMapping | dict[str, Any]) -> dict[str, Any]:
    return {
        "booking_id": str(booking["booking_id"]),
        "car_id": str(booking["car_id"]),
        "status": booking["status"],
        "created_at": utc_json(booking["created_at"]),
        "expires_at": utc_json(booking["expires_at"]),
    }


def expire_booking(
    db: Connection,
    booking: dict[str, Any],
    now: datetime,
    request_id: UUID,
) -> None:
    if booking["status"] == "active" and now >= booking["expires_at"]:
        release_booking(db, booking, "expired", now, request_id)


def release_booking(
    db: Connection,
    booking: dict[str, Any],
    status: str,
    now: datetime,
    request_id: UUID,
) -> None:
    booking["status"] = status
    db.exec_driver_sql(
        "UPDATE bookings SET status = %s WHERE booking_id = %s",
        (status, booking["booking_id"]),
    )
    delete_slot(db, booking["booking_id"])
    emit(db, f"booking.{status}", request_id, now, booking, occupied=False)


def delete_slot(db: Connection, booking_id: UUID) -> None:
    db.exec_driver_sql(
        "DELETE FROM active_rentals WHERE booking_id = %s",
        (booking_id,),
    )


def load_trip(
    db: Connection,
    user_id: UUID,
    trip_id: UUID,
    *,
    lock: bool = False,
) -> RowMapping:
    sql = TRIP_SELECT + " WHERE t.trip_id = %(trip_id)s AND b.user_id = %(user_id)s"
    if lock:
        sql += " FOR UPDATE OF t"
    row = query(db, sql, trip_id=trip_id, user_id=user_id).one_or_none()
    if row is None:
        raise ApiError("not_found")
    return row


def trip_json(trip: RowMapping | dict[str, Any]) -> dict[str, Any]:
    total = trip["total_kopecks"]
    return {
        "trip_id": str(trip["trip_id"]),
        "booking_id": str(trip["booking_id"]),
        "car_id": str(trip["car_id"]),
        "status": trip["status"],
        "started_at": utc_json(trip["started_at"]),
        "ended_at": utc_json(trip["ended_at"]) if trip["ended_at"] else None,
        "total_kopecks": int(total) if total is not None else None,
        "payment_status": trip["payment_status"],
    }


def open_trip_segment(db: Connection, trip_id: UUID) -> RowMapping:
    return query(
        db,
        "SELECT * FROM trip_segments WHERE trip_id = %(trip_id)s AND ended_at IS NULL",
        trip_id=trip_id,
    ).one()


def close_segment(
    db: Connection,
    trip_id: UUID,
    segment_no: int,
    now: datetime,
) -> None:
    db.exec_driver_sql(
        "UPDATE trip_segments SET ended_at = %s WHERE trip_id = %s AND segment_no = %s",
        (now, trip_id, segment_no),
    )


def open_segment(
    db: Connection,
    trip_id: UUID,
    segment_no: int,
    mode: str,
    now: datetime,
) -> None:
    db.exec_driver_sql(
        "INSERT INTO trip_segments (trip_id, segment_no, mode, started_at) VALUES "
        "(%s, %s, %s, %s)",
        (trip_id, segment_no, mode, now),
    )


def payment_replayed(
    db: Connection,
    event_id: UUID,
    trip_id: UUID,
    amount: int,
) -> bool:
    previous = query(
        db,
        "SELECT trip_id, amount_kopecks FROM payments WHERE payment_event_id = "
        "%(event_id)s",
        event_id=event_id,
    ).one_or_none()
    if previous and (
        previous["trip_id"] != trip_id or previous["amount_kopecks"] != amount
    ):
        raise ApiError("payment_event_conflict")
    return previous is not None


def emit(
    db: Connection,
    topic: str,
    request_id: UUID,
    now: datetime,
    resource: RowMapping | dict[str, UUID],
    *,
    occupied: bool | None = None,
    **data: object,
) -> None:
    for key in ("booking_id", "car_id", "trip_id"):
        if key in resource:
            data[key] = str(resource[key])
    if occupied is not None:
        version = db.exec_driver_sql(
            """
            INSERT INTO car_versions (car_id, car_version) VALUES (%s, 1)
            ON CONFLICT (car_id) DO UPDATE SET car_version = car_versions.car_version +
                1
            RETURNING car_version
            """,
            (resource["car_id"],),
        ).scalar_one()
        data.update(car_version=version, occupied=occupied)
    event_id = uuid4()
    body = {
        "event_id": str(event_id),
        "request_id": str(request_id),
        "occurred_at": utc_json(now),
        "data": data,
    }
    db.exec_driver_sql(
        "INSERT INTO outbox_events (event_id, subject, body, occurred_at) VALUES (%s, "
        "%s, %s, %s)",
        (event_id, f"rental.v1.{topic}", Jsonb(body), now),
    )


def booking_is_active(booking: dict[str, Any], now: datetime) -> bool:
    return bool(
        booking["status"] == "active"
        and booking["created_at"] <= now < booking["expires_at"],
    )
