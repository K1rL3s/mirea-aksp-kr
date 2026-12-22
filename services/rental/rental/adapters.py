import asyncio
import json
import logging
from collections.abc import Awaitable
from datetime import datetime
from math import ceil
from typing import Any, Protocol
from uuid import UUID

import httpx
import nats
from nats.aio.client import Client
from nats.errors import Error as NatsError
from nats.js.api import RetentionPolicy, StorageType
from nats.js.client import JetStreamContext
from nats.js.errors import NotFoundError
from pydantic import BaseModel, ValidationError
from redis.exceptions import RedisError

from services.nats_connection import connect_broker
from services.telematics import COMMAND_TOPIC, DEADLINE_HEADER, Confirmation

from .domain import ApiError, Attempt, seconds_until, utc_json
from .schemas import FinishCheck, Telemetry, Terms

STREAM = "RENTAL_EVENTS"
BOOKING_KEY = "rental:booking:"
LOGGER = logging.getLogger("uvicorn.error")


class RentalUpstreams:
    def __init__(
        self,
        http: httpx.AsyncClient,
        fleet_url: str,
        fleet_token: str,
        iot_url: str,
        iot_token: str,
    ) -> None:
        self.http = http
        self.fleet_url = fleet_url
        self.fleet_token = fleet_token
        self.iot_url = iot_url
        self.iot_token = iot_token

    async def terms(self, car_id: UUID, request_id: UUID) -> dict[str, Any] | None:
        return await self.exchange(
            "GET",
            f"{self.fleet_url}/internal/v1/cars/{car_id}/rental-terms",
            self.fleet_token,
            request_id,
            Terms,
            not_found=True,
        )

    async def finish_zone(self, car_id: UUID, request_id: UUID) -> UUID:
        telemetry = await self.exchange(
            "GET",
            f"{self.iot_url}/internal/v1/cars/{car_id}/telemetry",
            self.iot_token,
            request_id,
            Telemetry,
            not_found=True,
        )
        if telemetry is None:
            raise ApiError("telemetry_unavailable")
        zone = await self.exchange(
            "POST",
            f"{self.fleet_url}/internal/v1/zones/finish-check",
            self.fleet_token,
            request_id,
            FinishCheck,
            body={"position": telemetry["position"]},
        )
        if zone is None or not zone["allowed"]:
            raise ApiError("outside_finish_zone")
        zone_id: UUID = zone["zone_id"]
        return zone_id

    async def exchange(
        self,
        method: str,
        url: str,
        token: str,
        request_id: UUID,
        schema: type[BaseModel],
        *,
        body: dict[str, Any] | None = None,
        not_found: bool = False,
    ) -> dict[str, Any] | None:
        headers = {"Authorization": f"Bearer {token}", "X-Request-ID": str(request_id)}
        try:
            response = await self.http.request(method, url, headers=headers, json=body)
            if not_found and response.status_code == httpx.codes.NOT_FOUND:
                return None
            response.raise_for_status()
            return schema.model_validate_json(response.content).model_dump()
        except (httpx.HTTPError, ValidationError) as error:
            raise ApiError("dependency_unavailable") from error


class RentalBroker:
    def __init__(self, url: str) -> None:
        self.url = url
        self.client: Client | None = None
        self.connect_lock = asyncio.Lock()
        self.stream_ready = False

    async def get_client(self) -> Client:
        async with self.connect_lock:
            if self.client is None or self.client.is_closed:
                self.client = await connect_broker("rental", self.url)
            if not self.client.is_connected:
                raise nats.errors.ConnectionReconnectingError
            return self.client

    async def close(self) -> None:
        if self.client is not None:
            await self.client.close()

    async def confirm(self, attempt: Attempt) -> dict[str, Any]:
        deadline = attempt.deadline
        limit = asyncio.get_running_loop().time() + seconds_until(deadline)
        try:
            async with asyncio.timeout_at(limit):
                client = await self.get_client()
                remaining = seconds_until(deadline)
                if remaining <= 0:
                    raise ApiError("vehicle_timeout")
                message = await client.request(
                    COMMAND_TOPIC,
                    json.dumps(attempt.command).encode(),
                    timeout=remaining,
                    headers={DEADLINE_HEADER: utc_json(deadline)},
                )
                confirmation = Confirmation.model_validate_json(
                    message.data,
                ).model_dump(mode="json")
                if (
                    all(
                        confirmation[key] == attempt.command[key]
                        for key in ("command_id", "request_id", "car_id", "action")
                    )
                    and seconds_until(deadline) > 0
                ):
                    return confirmation
        except (NatsError, OSError, TimeoutError, ValidationError):
            pass
        await asyncio.sleep(max(0, seconds_until(deadline)))
        raise ApiError("vehicle_timeout")

    async def jetstream(self) -> JetStreamContext:
        client = await self.get_client()
        js = client.jetstream(timeout=1)
        if not self.stream_ready:
            try:
                await js.stream_info(STREAM)
            except NotFoundError:
                await js.add_stream(
                    name=STREAM,
                    subjects=["rental.v1.>"],
                    max_age=7 * 86400,
                    storage=StorageType.FILE,
                    retention=RetentionPolicy.LIMITS,
                )
            self.stream_ready = True
        return js

    async def publish(self, event_id: UUID, subject: str, body: dict[str, Any]) -> None:
        js = await self.jetstream()
        try:
            await js.publish(
                subject,
                json.dumps(body).encode(),
                stream=STREAM,
                headers={"Nats-Msg-Id": str(event_id)},
            )
        except (NotFoundError, nats.js.errors.NoStreamResponseError):
            self.stream_ready = False
            raise


class RedisBookingExpiry:
    def __init__(self, redis: "ExpiryStore") -> None:
        self.redis = redis

    async def schedule(self, booking_id: str, expires_at: str) -> None:
        ttl = ceil(seconds_until(datetime.fromisoformat(expires_at)) * 1000)
        if ttl > 0:
            try:
                await self.redis.set(BOOKING_KEY + booking_id, "1", px=ttl)
            except RedisError as error:
                LOGGER.warning("rental Redis expiry key: %s", error)


class ExpiryStore(Protocol):
    def set(self, key: str, value: str, /, *, px: int) -> Awaitable[object]: ...
