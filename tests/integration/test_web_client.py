import json
from collections.abc import Iterator
from html.parser import HTMLParser
from pathlib import Path
from uuid import UUID

import httpx
import pytest

from infra.openapi import public


def test_nginx_serves_spa_and_swagger_assets(web: httpx.Client) -> None:
    for path, marker in (("/", 'id="root"'), ("/api-docs/", 'id="swagger-ui"')):
        response = web.get(path)
        assert response.status_code == 200
        assert marker in response.text
        parser = Scripts()
        parser.feed(response.text)
        assert parser.sources
        for asset in parser.sources:
            assert asset.startswith("/")
            script = web.get(asset)
            assert script.status_code == 200
            assert "javascript" in script.headers["Content-Type"]

    for path in (
        "/docs",
        "/redoc",
        "/openapi.json",
        "/internal/v1/cars",
        "/health",
        "/metrics",
        "/api-docs/unknown",
        "/assets/missing.js",
    ):
        assert web.get(path).status_code == 404


def test_public_openapi_uses_the_live_routes_and_user_jwt(web: httpx.Client) -> None:
    response = web.get("/api-docs/openapi.json")
    assert response.status_code == 200
    spec = response.json()
    assert spec == public.public_schema()
    paths = spec["paths"]
    assert {
        (method, path.removeprefix("/api/v1")): operation["x-access"]
        for path, methods in paths.items()
        for method, operation in methods.items()
        if path.startswith("/api/v1/")
    } == {
        ("post", "/auth/register"): "public",
        ("post", "/auth/login"): "public",
        ("get", "/auth/me"): "authenticated",
        ("put", "/auth/me/license"): "client",
        ("put", "/operator/users/{user_id}/license/verification"): "operator",
        ("get", "/cars/nearby"): "client",
        ("get", "/zones"): "client",
        ("get", "/rentals/active"): "client",
        ("post", "/bookings"): "client",
        ("get", "/bookings/{booking_id}"): "client",
        ("post", "/bookings/{booking_id}/cancel"): "client",
        ("post", "/bookings/{booking_id}/start"): "client",
        ("get", "/trips"): "client",
        ("get", "/trips/{trip_id}"): "client",
        ("post", "/trips/{trip_id}/wait"): "client",
        ("post", "/trips/{trip_id}/resume"): "client",
        ("post", "/trips/{trip_id}/finish"): "client",
        ("get", "/operator/cars"): "operator",
        ("put", "/operator/cars/{car_id}"): "operator",
        ("get", "/operator/cars/{car_id}/telemetry"): "operator",
        ("get", "/operator/tariffs"): "operator",
        ("put", "/operator/tariffs/{tariff_id}"): "operator",
        ("get", "/operator/zones"): "operator",
        ("put", "/operator/zones/{zone_id}"): "operator",
        ("post", "/payments/webhook"): "operator",
    }
    assert all(path.startswith("/api/v1/") for path in paths)
    assert spec["components"]["securitySchemes"] == {
        "UserJWT": {"type": "http", "scheme": "bearer", "bearerFormat": "JWT"},
    }
    operations = [operation for path in paths.values() for operation in path.values()]
    assert len({item["operationId"] for item in operations}) == len(operations)
    for path, methods in paths.items():
        for operation in methods.values():
            if path in {"/api/v1/auth/login", "/api/v1/auth/register"}:
                assert operation["security"] == []
            else:
                assert operation["security"] == [{"UserJWT": []}]
            for status, definition in operation["responses"].items():
                response = definition
                if "$ref" in response:
                    name = response["$ref"].rsplit("/", 1)[-1]
                    response = spec["components"]["responses"][name]
                assert response["headers"]["X-Request-ID"] == {
                    "$ref": "#/components/headers/RequestId",
                }
                if int(status) >= 400:
                    assert response["content"]["application/json"]["schema"] == {
                        "$ref": "#/components/schemas/ApiError",
                    }

    assert spec["components"]["headers"]["RequestId"]["schema"] == {
        "type": "string",
        "format": "uuid",
    }
    unauthorized = web.get("/api/v1/auth/me")
    assert unauthorized.status_code == 401
    assert UUID(unauthorized.headers["X-Request-ID"]) == UUID(
        unauthorized.json()["error"]["request_id"],
    )

    assert "422" not in paths["/api/v1/auth/me"]["get"]["responses"]
    assert "422" in paths["/api/v1/cars/nearby"]["get"]["responses"]
    assert "404" not in paths["/api/v1/payments/webhook"]["post"]["responses"]
    assert "404" in paths["/api/v1/trips/{trip_id}"]["get"]["responses"]

    assert not any(
        parameter["in"] == "header" and parameter["name"].lower() != "idempotency-key"
        for operation in operations
        for parameter in operation.get("parameters", [])
    )
    booking = paths["/api/v1/bookings"]["post"]
    [key] = booking["parameters"]
    assert (key["name"], key["in"], key["required"]) == (
        "Idempotency-Key",
        "header",
        True,
    )
    assert key["schema"]["format"] == "uuid"
    assert "UUID" in key["description"]
    payment = paths["/api/v1/payments/webhook"]["post"]
    assert payment["tags"] == ["Оплата"]
    payment_ref = payment["requestBody"]["content"]["application/json"]["schema"][
        "$ref"
    ]
    payment_model = spec["components"]["schemas"][payment_ref.rsplit("/", 1)[-1]]
    assert payment_model["required"] == [
        "event_id",
        "trip_id",
        "amount_kopecks",
        "status",
    ]
    assert payment_model["properties"]["amount_kopecks"]["type"] == "integer"


@pytest.fixture
def web() -> Iterator[httpx.Client]:
    with httpx.Client(base_url="http://nginx", timeout=5) as client:
        yield client


class Scripts(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.sources: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag == "script":
            source = dict(attrs).get("src")
            if source:
                self.sources.append(source)


@pytest.mark.parametrize(
    "rule",
    ["shared_errors", "rental_errors", "demo", "swagger_controls"],
)
def test_swagger_documents_the_scenario(web: httpx.Client, rule: str) -> None:
    spec = web.get("/api-docs/openapi.json").json()
    paths = spec["paths"]
    nearby = paths["/api/v1/cars/nearby"]["get"]
    if rule == "shared_errors":
        assert nearby["responses"]["429"] == {
            "$ref": "#/components/responses/RateLimited",
        }
        assert (
            paths["/api/v1/auth/login"]["post"]["responses"]["429"]
            == nearby["responses"]["429"]
        )
    elif rule == "rental_errors":
        finish = paths["/api/v1/trips/{trip_id}/finish"]["post"]
        examples = finish["responses"]["409"]["content"]["application/json"]["examples"]
        assert (
            examples["outside_finish_zone"]["value"]["error"]["code"]
            == "outside_finish_zone"
        )
        verify = paths["/api/v1/operator/users/{user_id}/license/verification"]["put"]
        assert "404" not in verify["responses"]
        assert (
            "409" not in paths["/api/v1/operator/zones/{zone_id}"]["put"]["responses"]
        )
    elif rule == "demo":
        assert nearby["tags"] == ["Автопарк"]
        [radius] = [
            parameter
            for parameter in nearby["parameters"]
            if parameter["name"] == "radius_m"
        ]
        assert radius["example"] == 2000
        assert "метрах" in radius["description"]
        body = paths["/api/v1/bookings"]["post"]["requestBody"]["content"][
            "application/json"
        ]
        assert body["example"]["car_id"] == "00000000-0000-4000-8000-000000000201"
    else:
        page = web.get("/api-docs/").text
        assert 'id="access-filter"' in page
        assert 'href="/api-docs/openapi.json" download="openapi.json"' in page
        assert web.get("/api-docs/index.html").text == page
        assert web.get("/api-docs/docs.css").status_code == 200


def test_public_examples_follow_the_exchange_file(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    examples = json.loads(public.EXAMPLES_PATH.read_text(encoding="utf-8"))
    examples["nearby"]["request"]["path"] = (
        "/api/v1/cars/nearby?lat=55.7558&lon=37.6173&radius_m=1357"
    )
    examples["start_success"] = examples.pop("start_retry")
    changed = tmp_path / "rest-examples.json"
    changed.write_text(json.dumps(examples), encoding="utf-8")
    monkeypatch.setattr(public, "EXAMPLES_PATH", changed)

    paths = public.public_schema()["paths"]
    nearby = paths["/api/v1/cars/nearby"]["get"]
    radius = next(p for p in nearby["parameters"] if p["name"] == "radius_m")
    start = paths["/api/v1/bookings/{booking_id}/start"]["post"]
    assert radius["example"] == 1357
    assert (
        start["responses"]["201"]["content"]["application/json"]["example"]
        == (examples["start_success"]["response"]["body"])
    )
