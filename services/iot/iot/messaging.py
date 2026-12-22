import asyncio
from datetime import UTC, datetime

from nats.aio.client import Client
from nats.aio.msg import Msg
from nats.errors import Error as NatsError
from prometheus_client import Counter
from pydantic import ValidationError
from redis.exceptions import RedisError

from services.nats_connection import LOGGER
from services.telematics import (
    DEADLINE_HEADER,
    LATEST_TOPIC,
    Command,
    Confirmation,
    Telemetry,
    device_topic,
    parse_deadline,
)

from .store import RedisTelematics


class IoTMessages:
    def __init__(self, nats: Client, store: RedisTelematics, accepted: Counter) -> None:
        self.nats = nats
        self.store = store
        self.accepted = accepted

    async def sample(self, message: Msg) -> None:
        try:
            telemetry = Telemetry.model_validate_json(message.data)
            if await self.store.accept(telemetry, message.data):
                self.accepted.inc()
                await self.nats.publish(LATEST_TOPIC, message.data)
        except (ValidationError, RedisError, NatsError) as error:
            LOGGER.warning("iot telemetry dropped: %s", error)

    async def command(self, message: Msg) -> None:
        if (
            not message.reply
            or not message.headers
            or DEADLINE_HEADER not in message.headers
        ):
            return
        try:
            wait_until = parse_deadline(message.headers[DEADLINE_HEADER])
            if wait_until <= datetime.now(UTC):
                return
            command = Command.model_validate_json(message.data)
            confirmation = await self.store.claim(command)
            if confirmation is None:
                remaining = (wait_until - datetime.now(UTC)).total_seconds()
                if remaining <= 0:
                    return
                budget = min(2.5, remaining)
                async with asyncio.timeout(budget):
                    response = await self.nats.request(
                        device_topic(command.car_id),
                        message.data,
                        headers={DEADLINE_HEADER: message.headers[DEADLINE_HEADER]},
                        timeout=budget,
                    )
                confirmation = Confirmation.model_validate_json(response.data)
                if not command.matches(confirmation):
                    LOGGER.warning(
                        "iot device confirmation disagrees with command %s",
                        command.command_id,
                    )
                    return
                await self.store.remember(command, confirmation)
            if datetime.now(UTC) < wait_until:
                await message.respond(confirmation.model_dump_json().encode())
        except (NatsError, RedisError, ValueError, TimeoutError) as error:
            LOGGER.warning("iot command had no confirmation: %s", error)
