from datetime import datetime
from typing import Annotated, Literal, Self
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, model_validator


class Empty(BaseModel):
    model_config = ConfigDict(extra="forbid")


class BookingInput(Empty):
    car_id: Annotated[UUID, Field(examples=["00000000-0000-4000-8000-000000000201"])]


class Booking(BaseModel):
    booking_id: UUID
    car_id: UUID
    status: Literal["active", "cancelled", "expired", "used"]
    created_at: datetime
    expires_at: datetime


class Trip(BaseModel):
    trip_id: UUID
    booking_id: UUID
    car_id: UUID
    status: Literal["driving", "waiting", "finished"]
    started_at: datetime
    ended_at: datetime | None
    total_kopecks: Annotated[
        int | None,
        Field(description="Стоимость поездки в копейках после завершения"),
    ]
    payment_status: Literal["pending", "paid"] | None


class ActiveRental(BaseModel):
    booking: Booking | None
    trip: Trip | None


class History(BaseModel):
    items: list[Trip]


class PaymentInput(Empty):
    event_id: UUID
    trip_id: UUID
    amount_kopecks: Annotated[
        int,
        Field(
            strict=True,
            ge=0,
            lt=2**63,
            description="Итоговая стоимость поездки в копейках",
        ),
    ]
    status: Literal["succeeded"]


class PaymentResult(BaseModel):
    status: Literal["ok"]


class Point(BaseModel):
    lat: Annotated[float, Field(strict=True, ge=-90, le=90, allow_inf_nan=False)]
    lon: Annotated[float, Field(strict=True, ge=-180, le=180, allow_inf_nan=False)]


class Telemetry(BaseModel):
    position: Point


class FinishCheck(BaseModel):
    allowed: bool
    zone_id: UUID | None

    @model_validator(mode="after")
    def requires_zone(self) -> Self:
        if self.allowed != (self.zone_id is not None):
            raise ValueError("Zone and allowance must agree")
        return self


class Tariff(BaseModel):
    tariff_id: UUID
    drive_kopecks_per_min: Annotated[int, Field(strict=True, ge=0, lt=2**63)]
    wait_kopecks_per_min: Annotated[int, Field(strict=True, ge=0, lt=2**63)]


class Terms(BaseModel):
    enabled: bool
    tariff: Tariff
    pickup_district: str | None
