from collections.abc import Iterable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID

COMMAND_BUDGET = timedelta(seconds=3)


class ApiError(Exception):
    def __init__(self, code: str) -> None:
        self.code = code
        super().__init__(code)


@dataclass(frozen=True)
class Operation:
    user_id: UUID
    path: str
    key: UUID
    request_id: UUID
    body: dict[str, Any]


@dataclass(frozen=True)
class Reply:
    status: int
    body: dict[str, Any]


@dataclass(frozen=True)
class Attempt:
    command: dict[str, Any]
    deadline: datetime


def utc_json(value: datetime) -> str:
    return value.astimezone(UTC).isoformat().replace("+00:00", "Z")


def fare(
    segments: Iterable[tuple[str, datetime, datetime]],
    driving: int,
    waiting: int,
) -> int:
    rates = {"driving": driving, "waiting": waiting}
    minute_us = timedelta(minutes=1) // timedelta.resolution
    total = 0
    for mode, start, end in segments:
        duration = end - start
        if duration < timedelta():
            raise ValueError("Negative segment duration")
        cost = (duration // timedelta.resolution) * rates[mode]
        total += (cost + minute_us // 2) // minute_us
    if total >= 2**63:
        raise ApiError("fare_overflow")
    return total


def seconds_until(deadline: datetime) -> float:
    return (deadline - datetime.now(UTC)).total_seconds()
