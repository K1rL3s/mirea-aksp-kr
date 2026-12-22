from typing import Annotated, Self
from uuid import UUID

from pydantic import AwareDatetime, BaseModel, Field, model_validator
from sqlalchemy import Engine, TextClause, text

Kopecks = Annotated[int, Field(strict=True, ge=0, lt=2**63)]


class RentalEvent(BaseModel):
    event_id: UUID
    request_id: UUID
    occurred_at: AwareDatetime
    data: dict[str, object]


class BookingFact(BaseModel):
    booking_id: UUID
    car_id: UUID
    pickup_district: str | None


class TripFact(BaseModel):
    trip_id: UUID
    booking_id: UUID
    car_id: UUID
    started_at: AwareDatetime
    ended_at: AwareDatetime
    finish_zone_id: UUID
    total_kopecks: Kopecks

    @model_validator(mode="after")
    def check_interval(self) -> Self:
        if self.ended_at < self.started_at:
            raise ValueError("ended_at precedes started_at")
        return self


class PaymentFact(BaseModel):
    trip_id: UUID
    payment_event_id: UUID
    amount_kopecks: Kopecks


FACTS: dict[str, tuple[type[BaseModel], TextClause]] = {
    "rental.v1.booking.created": (
        BookingFact,
        text("""
            INSERT INTO booking_facts (booking_id, car_id, created_at, pickup_district)
            VALUES (:booking_id, :car_id, :occurred_at, :pickup_district)
            ON CONFLICT DO NOTHING
        """),
    ),
    "rental.v1.trip.finished": (
        TripFact,
        text("""
            INSERT INTO trip_facts
                (trip_id, booking_id, car_id, started_at, ended_at, finish_zone_id,
                    total_kopecks)
            VALUES (:trip_id, :booking_id, :car_id, :started_at, :ended_at,
                :finish_zone_id, :total_kopecks)
            ON CONFLICT DO NOTHING
        """),
    ),
    "rental.v1.payment.succeeded": (
        PaymentFact,
        text("""
            INSERT INTO payment_facts (trip_id, payment_event_id, paid_at,
                amount_kopecks)
            VALUES (:trip_id, :payment_event_id, :occurred_at, :amount_kopecks)
            ON CONFLICT DO NOTHING
        """),
    ),
}


class PostgresAnalytics:
    def __init__(self, engine: Engine) -> None:
        self.engine = engine

    def project(self, subject: str, event: RentalEvent) -> bool:
        fact = FACTS.get(subject)
        fields = fact[0].model_validate(event.data).model_dump() if fact else None
        with self.engine.begin() as connection:
            recorded = connection.execute(
                text("""
                    INSERT INTO processed_events (event_id) VALUES (:event_id)
                    ON CONFLICT DO NOTHING RETURNING event_id
                """),
                {"event_id": event.event_id},
            ).scalar_one_or_none()
            if recorded is None:
                return False
            if fact and fields is not None:
                connection.execute(fact[1], fields | {"occurred_at": event.occurred_at})
        return True

    def check(self) -> None:
        with self.engine.connect() as connection:
            connection.execute(text("SELECT 1"))
