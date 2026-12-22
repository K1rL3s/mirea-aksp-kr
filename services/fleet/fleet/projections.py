from nats.aio.msg import Msg
from pydantic import ValidationError
from sqlalchemy.exc import SQLAlchemyError
from starlette.concurrency import run_in_threadpool

from services.nats_connection import LOGGER
from services.telematics import Telemetry

from .schemas import Occupancy, RentalEvent
from .store import PostgresFleet

OCCUPANCY_TOPICS = {
    "rental.v1.booking.created",
    "rental.v1.booking.cancelled",
    "rental.v1.booking.expired",
    "rental.v1.trip.started",
    "rental.v1.trip.finished",
}


class FleetProjections:
    def __init__(self, store: PostgresFleet) -> None:
        self.store = store

    async def update_position(self, message: Msg) -> None:
        try:
            telemetry = Telemetry.model_validate_json(message.data)
            if not telemetry.is_future():
                await run_in_threadpool(self.store.project_position, telemetry)
        except (ValidationError, SQLAlchemyError) as error:
            LOGGER.warning("fleet telemetry dropped: %s", error)

    async def update_occupancy(self, message: Msg) -> None:
        try:
            event = RentalEvent.model_validate_json(message.data)
            occupancy = (
                Occupancy.model_validate(event.data)
                if message.subject in OCCUPANCY_TOPICS
                else None
            )
        except ValidationError as error:
            LOGGER.warning(
                "fleet rejected invalid %s event: %s",
                message.subject,
                error,
            )
            await message.term()
            return
        try:
            await run_in_threadpool(
                self.store.project_occupancy,
                event.event_id,
                occupancy,
            )
        except SQLAlchemyError as error:
            LOGGER.warning(
                "fleet could not project event %s: %s",
                event.event_id,
                error,
            )
            await message.nak(delay=1)
            return
        await message.ack()
