import asyncio
import logging
import os
from collections.abc import Awaitable, Callable

from nats.aio.client import Client
from nats.aio.msg import Msg
from nats.errors import Error as NatsError, TimeoutError as NatsTimeout
from nats.js.api import AckPolicy, ConsumerConfig, DeliverPolicy
from nats.js.errors import NotFoundError

LOGGER = logging.getLogger("uvicorn.error")
RENTAL_EVENTS_STREAM = "RENTAL_EVENTS"


async def connect_broker(role: str, url: str = "nats://nats:4222") -> Client:
    async def report_error(error: Exception) -> None:
        LOGGER.warning("%s NATS connection: %s", role, error)

    client = Client()
    try:
        async with asyncio.timeout(3):
            await client.connect(
                url,
                user=role,
                password=os.environ[f"NATS_{role.upper()}_PASSWORD"],
                inbox_prefix=f"_INBOX.{role}".encode(),
                connect_timeout=1,
                reconnect_time_wait=0.5,  # type: ignore[arg-type]
                max_reconnect_attempts=-1,
                name=role,
                error_cb=report_error,
            )
    except (NatsError, OSError, TimeoutError, asyncio.CancelledError):
        await client.close()
        raise
    return client


async def consume_rental_events(
    client: Client,
    durable: str,
    receive: Callable[[Msg], Awaitable[None]],
) -> None:
    jetstream = client.jetstream(timeout=1)
    while True:
        try:
            try:
                await jetstream.consumer_info(RENTAL_EVENTS_STREAM, durable)
            except NotFoundError:
                await jetstream.add_consumer(
                    RENTAL_EVENTS_STREAM,
                    config=ConsumerConfig(
                        name=durable,
                        durable_name=durable,
                        deliver_policy=DeliverPolicy.ALL,
                        ack_policy=AckPolicy.EXPLICIT,
                    ),
                )
            consumer = await jetstream.pull_subscribe_bind(
                consumer=durable,
                stream=RENTAL_EVENTS_STREAM,
            )
            try:
                while client.is_connected:
                    try:
                        messages = await consumer.fetch(10, timeout=1)
                    except NatsTimeout:
                        continue
                    for message in messages:
                        await receive(message)
            finally:
                await consumer.unsubscribe()
        except NotFoundError:
            pass
        except NatsError as error:
            LOGGER.warning("Rental consumer %s unavailable: %s", durable, error)
        await asyncio.sleep(0.5)
