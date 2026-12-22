import json
import os
from datetime import UTC, datetime, timedelta
from uuid import UUID

from redis.asyncio import Redis

from services.telematics import Command, Confirmation, Telemetry

EPOCH = datetime(1970, 1, 1, tzinfo=UTC)
ACCEPT_SAMPLE = """
local current = redis.call('HGET', KEYS[1], 'observed_at')
if current and current >= ARGV[1] then return 0 end
redis.call('HSET', KEYS[1], 'observed_at', ARGV[1], 'body', ARGV[2])
return 1
"""
APPLY_COMMAND = """
local time = redis.call('TIME')
local now = tonumber(time[1]) * 1000000 + tonumber(time[2])
local stamp = string.format('%.0f', now)
local stored = redis.call('GET', KEYS[1])
if stored then
    local record = cjson.decode(stored)
    if record[1] == ARGV[1] then return {record[2], record[3]} end
    return {'device_rejected', stamp}
end
if now >= tonumber(ARGV[2]) then
    redis.call('SET', KEYS[1], cjson.encode({ARGV[1], 'expired', stamp}))
    return {'expired', stamp}
end
if now >= tonumber(ARGV[3]) then return nil end
redis.call('MSET', KEYS[1], cjson.encode({ARGV[1], '', stamp}), KEYS[2], ARGV[4])
return {'', stamp}
"""


class RedisTelematics:
    def __init__(self) -> None:
        self.redis = Redis(
            host="redis",
            username="iot",
            password=os.environ["REDIS_IOT_PASSWORD"],
            socket_connect_timeout=0.5,
            socket_timeout=1,
            decode_responses=True,
        )

    async def accept(self, telemetry: Telemetry, payload: bytes) -> bool:
        if telemetry.is_future():
            return False
        observed_at = telemetry.observed_at.isoformat(timespec="microseconds")
        return bool(
            await self.redis.eval(
                ACCEPT_SAMPLE,
                1,
                f"iot:telemetry:{telemetry.car_id}",
                observed_at,
                payload,
            ),
        )

    async def latest(self, car_id: UUID) -> Telemetry | None:
        payload = await self.redis.hget(f"iot:telemetry:{car_id}", "body")
        return Telemetry.model_validate_json(payload) if payload is not None else None

    async def claim(self, command: Command) -> Confirmation | None:
        key = f"iot:command:{command.command_id}"
        identity = command.model_dump_json()
        pending = json.dumps({"command": identity, "confirmation": None})
        previous = await self.redis.set(key, pending, nx=True, get=True)
        if previous is None:
            return None
        if isinstance(previous, bool):
            raise TypeError("Expected the previous command from Redis")
        stored = json.loads(previous)
        if stored["command"] != identity:
            return Confirmation.for_command(
                command,
                datetime.now(UTC),
                "device_rejected",
            )
        if stored["confirmation"] is not None:
            return Confirmation.model_validate(stored["confirmation"])
        return None

    async def remember(self, command: Command, confirmation: Confirmation) -> None:
        await self.redis.set(
            f"iot:command:{command.command_id}",
            json.dumps(
                {
                    "command": command.model_dump_json(),
                    "confirmation": confirmation.model_dump(mode="json"),
                },
            ),
        )

    async def execute(
        self,
        command: Command,
        wait_until: datetime,
    ) -> Confirmation | None:
        outcome = await self.redis.eval(
            APPLY_COMMAND,
            2,
            f"iot:device:command:{command.command_id}",
            f"iot:device:doors:{command.car_id}",
            command.model_dump_json(),
            micros(command.valid_until),
            micros(wait_until),
            "locked" if command.action == "lock" else "unlocked",
        )
        if outcome is None:
            return None
        reason, at = outcome
        return Confirmation.for_command(
            command,
            EPOCH + timedelta(microseconds=int(at)),
            reason or None,
        )

    async def doors_locked(self, car_id: UUID) -> bool:
        return await self.redis.get(f"iot:device:doors:{car_id}") != "unlocked"


def micros(value: datetime) -> int:
    delta = value - EPOCH
    return (delta.days * 86400 + delta.seconds) * 1_000_000 + delta.microseconds
