from collections.abc import Callable
from datetime import datetime
from typing import Any, Protocol
from uuid import UUID

from .domain import Attempt, Operation, Reply


class RentalPersistence(Protocol):
    def replay(self, operation: Operation, /) -> Reply | None: ...

    def book(
        self, operation: Operation, car_id: UUID, terms: dict[str, Any] | None, /
    ) -> tuple[Reply, bool]: ...

    def prepare_start(
        self, operation: Operation, booking_id: UUID, deadline: datetime, /
    ) -> Attempt | Reply: ...

    def complete_start(
        self, operation: Operation, booking_id: UUID, confirmation: dict[str, Any], /
    ) -> Reply: ...

    def prepare_finish(
        self,
        operation: Operation,
        trip_id: UUID,
        zone_id: UUID | None = None,
        deadline: datetime | None = None,
        /,
    ) -> Attempt | Reply | UUID: ...

    def complete_finish(
        self, operation: Operation, trip_id: UUID, confirmation: dict[str, Any], /
    ) -> Reply: ...


class RentalServices(Protocol):
    async def terms(
        self, car_id: UUID, request_id: UUID, /
    ) -> dict[str, Any] | None: ...

    async def finish_zone(self, car_id: UUID, request_id: UUID, /) -> UUID: ...


class VehicleCommands(Protocol):
    async def confirm(self, attempt: Attempt, /) -> dict[str, Any]: ...


class BookingExpiry(Protocol):
    async def schedule(self, booking_id: str, expires_at: str, /) -> None: ...


class Run(Protocol):
    async def __call__[Result, **P](
        self,
        func: Callable[P, Result],
        *args: P.args,
        **kwargs: P.kwargs,
    ) -> Result: ...
