import asyncio
from datetime import UTC, datetime
from uuid import UUID

from nats.aio.client import Client
from nats.aio.msg import Msg
from nats.errors import Error as NatsError
from redis.exceptions import RedisError

from services.nats_connection import LOGGER, connect_broker
from services.telematics import (
    DEADLINE_HEADER,
    RAW_TOPIC,
    Command,
    Confirmation,
    Point,
    Telemetry,
    device_topic,
    parse_deadline,
)

from .store import RedisTelematics

CAR_ID = UUID("00000000-0000-4000-8000-000000000201")
ROUTE = ((55.7558, 37.6173), (55.7564, 37.6191), (55.7556, 37.6200), (55.7551, 37.6182))


class Simulator:
    def __init__(self, nats: Client, store: RedisTelematics) -> None:
        self.nats = nats
        self.store = store

    async def run(self) -> None:
        await self.nats.subscribe(device_topic(CAR_ID), cb=self.command)
        await self.nats.flush()
        previous = await self.store.latest(CAR_ID)
        lat, lon = (
            (previous.position.lat, previous.position.lon) if previous else ROUTE[0]
        )
        waypoint = ROUTE.index((lat, lon)) if (lat, lon) in ROUTE else -1
        fuel = previous.fuel_pct if previous else 80.0
        while True:
            try:
                locked = await self.store.doors_locked(CAR_ID)
                if not locked:
                    waypoint = (waypoint + 1) % len(ROUTE)
                    lat, lon = ROUTE[waypoint]
                    fuel = max(0.0, round(fuel - 0.1, 1))
                sample = Telemetry(
                    car_id=CAR_ID,
                    observed_at=datetime.now(UTC),
                    position=Point(lat=lat, lon=lon),
                    fuel_pct=fuel,
                    doors_locked=locked,
                    ignition_on=not locked,
                )
                await self.nats.publish(RAW_TOPIC, sample.model_dump_json().encode())
            except (RedisError, NatsError) as error:
                LOGGER.warning("simulator sample failed: %s", error)
            await asyncio.sleep(5)

    async def command(self, message: Msg) -> None:
        if (
            not message.reply
            or not message.headers
            or DEADLINE_HEADER not in message.headers
        ):
            return
        try:
            command = Command.model_validate_json(message.data)
            deadline = parse_deadline(message.headers[DEADLINE_HEADER])
            if command.car_id == CAR_ID:
                confirmation = await self.store.execute(command, deadline)
            else:
                confirmation = Confirmation.for_command(
                    command,
                    datetime.now(UTC),
                    "device_rejected",
                )
            if confirmation is not None:
                await message.respond(confirmation.model_dump_json().encode())
        except (NatsError, RedisError, ValueError) as error:
            LOGGER.warning("simulator command failed: %s", error)


async def main() -> None:
    store = RedisTelematics()
    try:
        async with await connect_broker("simulator") as nats:
            await Simulator(nats, store).run()
    finally:
        await store.redis.aclose()


if __name__ == "__main__":
    asyncio.run(main())
