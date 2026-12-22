from datetime import UTC, datetime, timedelta
from typing import Annotated, Literal, Self
from uuid import UUID

from pydantic import (
    AwareDatetime,
    BaseModel,
    Field,
    StrictBool,
    field_validator,
    model_validator,
)

RAW_TOPIC = "iot.v1.telemetry.raw"
LATEST_TOPIC = "iot.v1.telemetry.latest"
COMMAND_TOPIC = "iot.v1.commands"
DEADLINE_HEADER = "X-Command-Deadline"


class Point(BaseModel):
    lat: Annotated[float, Field(strict=True, ge=-90, le=90, allow_inf_nan=False)]
    lon: Annotated[float, Field(strict=True, ge=-180, le=180, allow_inf_nan=False)]


class Telemetry(BaseModel):
    car_id: UUID
    observed_at: Annotated[
        AwareDatetime,
        Field(strict=True, description="Время замера в UTC"),
    ]
    position: Point
    fuel_pct: Annotated[
        float,
        Field(
            strict=True,
            ge=0,
            le=100,
            allow_inf_nan=False,
            description="Уровень топлива в процентах",
        ),
    ]
    doors_locked: StrictBool
    ignition_on: StrictBool

    @field_validator("observed_at")
    @classmethod
    def normalize_observed_at(cls, value: datetime) -> datetime:
        return value.astimezone(UTC)

    def is_future(self) -> bool:
        return self.observed_at > datetime.now(UTC) + timedelta(seconds=5)


class CommandIdentity(BaseModel):
    command_id: UUID
    request_id: UUID
    car_id: UUID
    action: Literal["unlock", "lock"]


class Command(CommandIdentity):
    valid_until: Annotated[AwareDatetime, Field(strict=True)]

    @field_validator("valid_until")
    @classmethod
    def normalize_deadline(cls, value: datetime) -> datetime:
        return value.astimezone(UTC)

    def matches(self, confirmation: "Confirmation") -> bool:
        return all(
            getattr(self, key) == getattr(confirmation, key)
            for key in CommandIdentity.model_fields
        )


class Confirmation(CommandIdentity):
    result: Literal["ok", "rejected"]
    confirmed_at: AwareDatetime
    reason: Literal["expired", "device_rejected"] | None

    @model_validator(mode="after")
    def requires_reason(self) -> Self:
        if (self.result == "ok") != (self.reason is None):
            raise ValueError("Command result and rejection reason must agree")
        return self

    @classmethod
    def for_command(
        cls,
        command: Command,
        at: datetime,
        reason: Literal["expired", "device_rejected"] | None = None,
    ) -> Self:
        return cls(
            **command.model_dump(include=set(CommandIdentity.model_fields)),
            result="ok" if reason is None else "rejected",
            confirmed_at=at,
            reason=reason,
        )


def device_topic(car_id: UUID) -> str:
    return f"iot.v1.device.{car_id}.commands"


def parse_deadline(value: str) -> datetime:
    deadline = datetime.fromisoformat(value)
    if deadline.utcoffset() != timedelta(0):
        raise ValueError("Expected a UTC deadline")
    return deadline
