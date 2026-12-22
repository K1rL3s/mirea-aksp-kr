import asyncio
import json
import os
from concurrent.futures import ThreadPoolExecutor
from http.client import HTTPMessage
from typing import Any
from urllib.error import HTTPError
from urllib.request import urlopen
from uuid import UUID, uuid4

import nats
import psycopg
import pytest
import redis
from alembic.config import Config
from alembic.script import ScriptDirectory
from nats.aio.client import Client
from psycopg import Connection

DATABASES = ("auth", "fleet", "rental", "analytics")


@pytest.mark.parametrize("role", DATABASES)
def test_postgres_role_owns_only_its_database(role: str) -> None:
    with postgres(role, role) as connection:
        connection.execute("CREATE TABLE b04_write_probe (value integer)")
        connection.execute("INSERT INTO b04_write_probe VALUES (42)")
        assert connection.execute("SELECT value FROM b04_write_probe").fetchone() == (
            42,
        )
        connection.rollback()

    for database in (*DATABASES, "postgres", "template1"):
        if database != role:
            with pytest.raises(psycopg.OperationalError, match="permission denied"):
                postgres(role, database).close()


def test_postgis_is_available_to_fleet() -> None:
    with postgres("fleet", "fleet") as connection:
        assert connection.execute(
            "SELECT ST_SRID(ST_SetSRID(ST_MakePoint(37, 55), 4326))",
        ).fetchone() == (4326,)


def test_grafana_can_connect_but_cannot_create_tables() -> None:
    with (
        postgres("grafana", "analytics") as connection,
        pytest.raises(psycopg.errors.InsufficientPrivilege),
    ):
        connection.execute("CREATE TABLE b04_forbidden (value integer)")

    with pytest.raises(psycopg.OperationalError, match="permission denied"):
        postgres("grafana", "rental").close()


@pytest.mark.parametrize("role", ["rental", "iot"])
def test_redis_user_can_only_access_its_prefix(role: str) -> None:
    other_prefix = "iot" if role == "rental" else "rental"
    suffix = f"b04:{uuid4().hex}"
    key = f"{role}:{suffix}"
    other_key = f"{other_prefix}:{suffix}"
    with redis_user(role) as client:
        assert client.set(key, "42", ex=30)
        assert client.get(key) == b"42"
        assert client.delete(key) == 1

        with pytest.raises(redis.exceptions.NoPermissionError):
            client.get(other_key)
        with pytest.raises(redis.exceptions.NoPermissionError):
            client.set(other_key, "42", ex=30)
        with pytest.raises(redis.exceptions.NoPermissionError):
            client.keys("*")


def test_redis_rejects_unauthenticated_requests() -> None:
    with (
        redis.Redis(host="redis") as client,
        pytest.raises(redis.exceptions.AuthenticationError),
    ):
        client.ping()


def test_redis_rental_can_receive_only_its_expiration_notifications() -> None:
    pattern = "__keyspace@0__:rental:*"
    with redis_user("rental") as client, client.pubsub() as subscription:
        subscription.psubscribe(pattern)
        assert subscription.get_message(timeout=2)["type"] == "psubscribe"

        key = "rental:b04:expiry"
        assert client.set(key, "1", px=100)
        message = subscription.get_message(timeout=5)
        assert message["channel"] == f"__keyspace@0__:{key}".encode()
        assert message["data"] == b"expired"

        subscription.psubscribe("__keyspace@0__:iot:*")
        with pytest.raises(redis.exceptions.NoPermissionError):
            subscription.get_message(timeout=2)


def test_jetstream_answers_requests() -> None:
    asyncio.run(check_jetstream())


@pytest.mark.parametrize(
    "path",
    ["/health", "/metrics", "/internal/v1/test", "/api/v2/test"],
)
def test_nginx_keeps_internal_routes_private(path: str) -> None:
    assert edge_status(path) == 404


def test_nginx_rate_limits_public_api() -> None:
    with ThreadPoolExecutor(max_workers=30) as pool:
        replies = list(pool.map(edge_response, ["/api/v1/b04-probe"] * 30))
    limited = [(headers, body) for status, headers, body in replies if status == 429]
    assert limited
    for headers, body in limited:
        error = json.loads(body)["error"]
        assert error["code"] == "rate_limited"
        assert error["request_id"] == str(UUID(headers["X-Request-ID"]))


@pytest.mark.parametrize("database", DATABASES)
def test_alembic_resolves_separate_revision_paths(database: str) -> None:
    config = Config("alembic.ini", ini_section=database)
    script = ScriptDirectory.from_config(config)
    service = "auth-gw" if database == "auth" else database
    assert len(script.version_locations) == 1
    assert script.version_locations[0].endswith(f"/services/{service}/migrations")


def postgres(role: str, database: str) -> Connection[tuple[Any, ...]]:
    return psycopg.connect(
        host="postgres",
        dbname=database,
        user=role,
        password=os.environ[f"POSTGRES_{role.upper()}_PASSWORD"],
        connect_timeout=3,
    )


def redis_user(role: str) -> redis.Redis:
    return redis.Redis(
        host="redis",
        username=role,
        password=os.environ[f"REDIS_{role.upper()}_PASSWORD"],
        socket_timeout=5,
        protocol=2,
    )


async def check_jetstream() -> None:
    async with await broker_connect() as client:
        jetstream = client.jetstream(timeout=2)
        stream = f"B04_{uuid4().hex}"
        subject = f"test.{stream}"
        await jetstream.add_stream(name=stream, subjects=[subject])
        try:
            ack = await jetstream.publish(subject, b"probe")
            message = await jetstream.get_msg(stream, seq=ack.seq)
            assert message.data == b"probe"
        finally:
            await jetstream.delete_stream(stream)


def edge_status(path: str) -> int:
    return edge_response(path)[0]


def edge_response(path: str) -> tuple[int, HTTPMessage, bytes]:
    try:
        response = urlopen(f"http://nginx{path}", timeout=5)
    except HTTPError as error:
        response = error
    with response:
        return response.status, response.headers, response.read()


async def broker_connect() -> Client:
    return await nats.connect(
        "nats://nats:4222",
        user="checks",
        password=os.environ["NATS_CHECKS_PASSWORD"],
        inbox_prefix=b"_INBOX.checks",
        connect_timeout=2,
    )


def test_nats_requires_component_credentials() -> None:
    async def authenticate() -> None:
        async with Client() as client:
            with pytest.raises(nats.errors.Error, match="Authorization Violation"):
                await client.connect(
                    "nats://nats:4222",
                    allow_reconnect=False,
                    connect_timeout=1,
                    max_reconnect_attempts=1,
                )

    asyncio.run(authenticate())


def require_row[Row](row: Row | None) -> Row:
    assert row is not None
    return row
