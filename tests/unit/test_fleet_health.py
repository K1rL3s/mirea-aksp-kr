import asyncio
from types import SimpleNamespace

import httpx
import pytest
from fastapi import FastAPI
from nats.js.errors import NotFoundError

from fleet import main
from fleet.store import PostgresFleet


@pytest.mark.parametrize(("stopped", "expected"), [(False, 200), (True, 503)])
def test_fleet_health_detects_stopped_rental_projection(
    monkeypatch: pytest.MonkeyPatch,
    stopped: bool,
    expected: int,
) -> None:
    monkeypatch.setenv("POSTGRES_FLEET_PASSWORD", "test")
    monkeypatch.setenv("AUTH_GW_FLEET_TOKEN", "gateway")
    monkeypatch.setenv("RENTAL_FLEET_TOKEN", "rental")

    async def check(_store: PostgresFleet) -> None:
        return None

    async def consumer_info(*_args: object) -> None:
        return None

    monkeypatch.setattr(PostgresFleet, "check", check)
    app = main.create_app()
    app.state.nats = SimpleNamespace(
        is_connected=True,
        jetstream=lambda **_options: SimpleNamespace(consumer_info=consumer_info),
    )
    app.state.consumer = SimpleNamespace(done=lambda: stopped)
    response = asyncio.run(health(app))
    assert response.status_code == expected


def test_fleet_health_detects_missing_jetstream_consumer(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("POSTGRES_FLEET_PASSWORD", "test")
    monkeypatch.setenv("AUTH_GW_FLEET_TOKEN", "gateway")
    monkeypatch.setenv("RENTAL_FLEET_TOKEN", "rental")

    async def check(_store: PostgresFleet) -> None:
        return None

    async def missing(*_args: object) -> None:
        raise NotFoundError

    monkeypatch.setattr(PostgresFleet, "check", check)
    app = main.create_app()
    app.state.nats = SimpleNamespace(
        is_connected=True,
        jetstream=lambda **_options: SimpleNamespace(consumer_info=missing),
    )
    app.state.consumer = SimpleNamespace(done=lambda: False)
    assert asyncio.run(health(app)).status_code == 503


async def health(app: FastAPI) -> httpx.Response:
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app),
        base_url="http://fleet",
    ) as client:
        return await client.get("/health")
