import asyncio
import json
import logging
from datetime import UTC, datetime
from typing import Any
from uuid import UUID

from .domain import COMMAND_BUDGET, ApiError, Attempt, Operation, Reply, seconds_until
from .ports import (
    BookingExpiry,
    RentalPersistence,
    RentalServices,
    Run,
    VehicleCommands,
)

LOGGER = logging.getLogger("uvicorn.error")


class RentalWorkflow:
    def __init__(
        self,
        store: RentalPersistence,
        upstreams: RentalServices,
        broker: VehicleCommands,
        expiry: BookingExpiry,
        run: Run,
    ) -> None:
        self.store = store
        self.upstreams = upstreams
        self.broker = broker
        self.expiry = expiry
        self.run = run

    async def book(
        self,
        operation: Operation,
        car_id: UUID,
        license_status: str,
    ) -> Reply:
        if saved := await self.run(self.store.replay, operation):
            return saved
        if license_status != "verified":
            raise ApiError("license_unverified")
        terms = await self.upstreams.terms(car_id, operation.request_id)
        reply, created = await self.run(self.store.book, operation, car_id, terms)
        if created:
            await self.expiry.schedule(
                reply.body["booking_id"],
                reply.body["expires_at"],
            )
        return reply

    async def start(
        self,
        operation: Operation,
        booking_id: UUID,
        received_at: datetime,
    ) -> Reply:
        deadline = received_at + COMMAND_BUDGET
        try:
            async with asyncio.timeout(max(0, seconds_until(deadline))):
                prepared = await self.run(
                    self.store.prepare_start,
                    operation,
                    booking_id,
                    deadline,
                )
        except TimeoutError as error:
            raise ApiError("vehicle_timeout") from error
        if isinstance(prepared, Reply):
            return prepared
        confirmation = await self.confirm(operation, prepared)
        return await self.run(
            self.store.complete_start,
            operation,
            booking_id,
            confirmation,
        )

    async def finish(self, operation: Operation, trip_id: UUID) -> Reply:
        prepared = await self.run(self.store.prepare_finish, operation, trip_id)
        if isinstance(prepared, UUID):
            zone = await self.upstreams.finish_zone(prepared, operation.request_id)
            deadline = datetime.now(UTC) + COMMAND_BUDGET
            try:
                async with asyncio.timeout(max(0, seconds_until(deadline))):
                    prepared = await self.run(
                        self.store.prepare_finish,
                        operation,
                        trip_id,
                        zone,
                        deadline,
                    )
            except TimeoutError as error:
                raise ApiError("vehicle_timeout") from error
        if isinstance(prepared, Reply):
            return prepared
        if isinstance(prepared, UUID):
            raise TypeError("Missing finish command after zone check")
        confirmation = await self.confirm(operation, prepared)
        return await self.run(
            self.store.complete_finish,
            operation,
            trip_id,
            confirmation,
        )

    async def confirm(self, operation: Operation, attempt: Attempt) -> dict[str, Any]:
        original = attempt.command["request_id"]
        if original != str(operation.request_id):
            LOGGER.info(
                json.dumps(
                    {
                        "event": "rental_command_retry",
                        "request_id": str(operation.request_id),
                        "original_request_id": original,
                        "command_id": attempt.command["command_id"],
                    },
                ),
            )
        return await self.broker.confirm(attempt)
