from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient
from nats.js.errors import NotFoundError

from services.fleet.fleet import main


@pytest.mark.parametrize(("stopped", "expected"), [(False, 200), (True, 503)])
def test_fleet_health_detects_stopped_rental_projection(monkeypatch, stopped, expected):
    monkeypatch.setenv("POSTGRES_FLEET_PASSWORD", "test")
    monkeypatch.setenv("AUTH_GW_FLEET_TOKEN", "gateway")
    monkeypatch.setenv("RENTAL_FLEET_TOKEN", "rental")

    async def check(_store):
        return None

    async def consumer_info(*_args):
        return None

    monkeypatch.setattr(main.PostgresFleet, "check", check)
    app = main.create_app()
    app.state.nats = SimpleNamespace(
        is_connected=True,
        jetstream=lambda timeout: SimpleNamespace(consumer_info=consumer_info),
    )
    app.state.consumer = SimpleNamespace(done=lambda: stopped)
    response = TestClient(app).get("/health")
    assert response.status_code == expected


def test_fleet_health_detects_missing_jetstream_consumer(monkeypatch):
    monkeypatch.setenv("POSTGRES_FLEET_PASSWORD", "test")
    monkeypatch.setenv("AUTH_GW_FLEET_TOKEN", "gateway")
    monkeypatch.setenv("RENTAL_FLEET_TOKEN", "rental")

    async def check(_store):
        return None

    async def missing(*_args):
        raise NotFoundError

    monkeypatch.setattr(main.PostgresFleet, "check", check)
    app = main.create_app()
    app.state.nats = SimpleNamespace(
        is_connected=True,
        jetstream=lambda timeout: SimpleNamespace(consumer_info=missing),
    )
    app.state.consumer = SimpleNamespace(done=lambda: False)
    assert TestClient(app).get("/health").status_code == 503
