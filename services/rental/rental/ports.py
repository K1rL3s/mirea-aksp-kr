from datetime import datetime
from typing import Protocol
from uuid import UUID

from .domain import Attempt, Operation, Reply


class RentalPersistence(Protocol):
    def replay(self, operation: Operation) -> Reply | None: ...

    def book(
        self, operation: Operation, car_id: UUID, terms: dict | None
    ) -> tuple[Reply, bool]: ...

    def prepare_start(
        self, operation: Operation, booking_id: UUID, deadline: datetime
    ) -> Attempt | Reply: ...

    def complete_start(
        self, operation: Operation, booking_id: UUID, confirmation: dict
    ) -> Reply: ...

    def prepare_finish(
        self,
        operation: Operation,
        trip_id: UUID,
        zone_id: UUID | None = None,
        deadline: datetime | None = None,
    ) -> Attempt | Reply | UUID: ...

    def complete_finish(
        self, operation: Operation, trip_id: UUID, confirmation: dict
    ) -> Reply: ...


class RentalServices(Protocol):
    async def terms(self, car_id: UUID, request_id: UUID) -> dict | None: ...

    async def finish_zone(self, car_id: UUID, request_id: UUID) -> UUID: ...


class VehicleCommands(Protocol):
    async def confirm(self, attempt: Attempt) -> dict: ...


class BookingExpiry(Protocol):
    async def schedule(self, booking_id: str, expires_at: str) -> None: ...
