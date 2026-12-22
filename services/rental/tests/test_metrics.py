import asyncio

import httpx
import pytest
from httpx import ASGITransport, AsyncClient
from prometheus_client.parser import text_string_to_metric_families
from sqlalchemy.exc import OperationalError

from rental.main import create_app
from rental.store import RentalStore


def test_database_outage_preserves_http_metrics(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    for setting in (
        "POSTGRES_RENTAL_PASSWORD",
        "REDIS_RENTAL_PASSWORD",
        "AUTH_GW_RENTAL_TOKEN",
        "RENTAL_FLEET_TOKEN",
        "RENTAL_IOT_TOKEN",
    ):
        monkeypatch.setenv(setting, "test")

    def database_unavailable(_store: RentalStore) -> None:
        raise OperationalError(None, None, RuntimeError("database unavailable"))

    monkeypatch.setattr(RentalStore, "active_counts", database_unavailable)

    async def scrape() -> httpx.Response:
        transport = ASGITransport(app=create_app())
        async with AsyncClient(transport=transport, base_url="http://rental") as client:
            assert (await client.get("/unknown")).status_code == 404
            return await client.get("/metrics")

    metrics = asyncio.run(scrape())
    assert metrics.status_code == 200
    names = {metric.name for metric in text_string_to_metric_families(metrics.text)}
    assert {"rental_http_requests", "rental_http_request_duration_seconds"} <= names
    assert "rental_active_rentals" not in names
