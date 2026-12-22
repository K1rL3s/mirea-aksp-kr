import os
from collections.abc import Iterator
from typing import Any
from uuid import UUID, uuid4

import httpx
import pytest
from psycopg import Connection

from tests.integration.test_auth_gateway import bearer, error

CENTER = {"lat": 55.7558, "lon": 37.6173}
ECONOMY = {
    "name": "Эконом",
    "drive_kopecks_per_min": 1190,
    "wait_kopecks_per_min": 450,
}


def test_seeded_car_and_zones_are_visible_through_nginx(
    edge: httpx.Client,
    driver: tuple[dict[str, Any], dict[str, str]],
) -> None:
    _, headers = driver
    response = edge.get(
        "/cars/nearby",
        headers=headers,
        params={**CENTER, "radius_m": 100},
    )
    (car,) = response.raise_for_status().json()["items"]
    assert (car["plate"], car["model"], car["position"]) == (
        "А123ВС777",
        "Kia Rio",
        CENTER,
    )
    assert car["distance_m"] == 0
    assert str(UUID(car["tariff"]["tariff_id"])) == car["tariff"]["tariff_id"]
    assert {key: car["tariff"][key] for key in ECONOMY} == ECONOMY
    zones = edge.get("/zones", headers=headers).raise_for_status().json()["items"]
    assert {zone["name"] for zone in zones} == {
        "Центр",
        "Шереметьево",
        "МИРЭА",
        "ВДНХ",
        "Парк Победы",
        "Технопарк",
        "Университет",
    }
    for zone in zones:
        assert zone["polygon"][0] == zone["polygon"][-1]
    center = next(zone for zone in zones if zone["name"] == "Центр")
    assert center["enabled"]
    assert center["district"] == "Центральный"


def test_nearby_filters_and_sorts_by_geodesic_distance(
    edge: httpx.Client,
    driver: tuple[dict[str, Any], dict[str, str]],
    fleet_db: Connection[tuple[Any, ...]],
) -> None:
    _, headers = driver
    ids = sorted(uuid4() for _ in range(6))
    near, first, second, far, disabled, occupied = ids
    try:
        for car_id, lon, enabled, busy in (
            (near, 36.001, True, False),
            (first, 36.0, True, False),
            (second, 36.0, True, False),
            (far, 36.003, True, False),
            (disabled, 36.0, False, False),
            (occupied, 36.0, True, True),
        ):
            fleet_db.execute(
                """
                INSERT INTO cars (car_id, plate, model, tariff_id, position, enabled,
                    occupied)
                SELECT %s, %s, 'Тест', tariff_id, ST_Point(%s, 54.0, 4326), %s, %s
                FROM tariffs WHERE name = 'Эконом'
                """,
                (car_id, str(car_id), lon, enabled, busy),
            )
        cars = (
            edge.get(
                "/cars/nearby",
                headers=headers,
                params={"lat": 54, "lon": 36, "radius_m": 100},
            )
            .raise_for_status()
            .json()["items"]
        )
        assert [car["car_id"] for car in cars] == [str(first), str(second), str(near)]
        assert [car["distance_m"] for car in cars] == pytest.approx(
            [0, 0, 65.6],
            abs=0.2,
        )
    finally:
        fleet_db.execute("DELETE FROM cars WHERE car_id = ANY(%s)", (ids,))


@pytest.mark.parametrize(
    "params",
    [{"lat": "nan"}, {"lon": 180.1}, {"radius_m": 10001}],
)
def test_nearby_validates_search_coordinates_and_radius(
    edge: httpx.Client,
    driver: tuple[dict[str, Any], dict[str, str]],
    params: dict[str, Any],
) -> None:
    _, headers = driver
    error(
        edge.get(
            "/cars/nearby",
            headers=headers,
            params={**CENTER, "radius_m": 1} | params,
        ),
        422,
        "validation_error",
    )


def test_operator_upserts_tariff_and_car_and_preserves_telemetry(
    edge: httpx.Client,
    driver: tuple[dict[str, Any], dict[str, str]],
    operator: dict[str, str],
    fleet: httpx.Client,
    fleet_db: Connection[tuple[Any, ...]],
) -> None:
    _, client = driver
    car_id, tariff_id = uuid4(), uuid4()
    tariff_path = f"/operator/tariffs/{tariff_id}"
    car_path = f"/operator/cars/{car_id}"
    tariff = {
        "name": "Тестовый",
        "drive_kopecks_per_min": 1020,
        "wait_kopecks_per_min": 0,
    }
    car = {
        "plate": str(car_id),
        "model": "Тестовая модель",
        "tariff_id": str(tariff_id),
        "position": CENTER,
        "enabled": True,
    }
    try:
        error(edge.get("/operator/cars", headers=client), 403, "forbidden")
        error(
            edge.put(
                tariff_path,
                headers=operator,
                json=tariff | {"wait_kopecks_per_min": -1},
            ),
            422,
            "validation_error",
        )
        error(
            edge.put(
                tariff_path,
                headers=operator,
                json=tariff | {"drive_kopecks_per_min": 2**63},
            ),
            422,
            "validation_error",
        )
        created_tariff = edge.put(tariff_path, headers=operator, json=tariff)
        assert created_tariff.status_code == 201
        assert created_tariff.json() == tariff | {"tariff_id": str(tariff_id)}
        repeated = edge.put(tariff_path, headers=operator, json=tariff)
        assert repeated.status_code == 200
        assert repeated.json() == created_tariff.json()

        error(
            edge.put(
                car_path,
                headers=operator,
                json=car | {"tariff_id": str(uuid4())},
            ),
            404,
            "not_found",
        )
        created = edge.put(car_path, headers=operator, json=car)
        assert created.status_code == 201
        assert created.json() == {
            "car_id": str(car_id),
            "plate": car["plate"],
            "model": car["model"],
            "position": CENTER,
            "tariff": created_tariff.json(),
            "enabled": True,
            "occupied": False,
        }
        error(
            edge.put(f"/operator/cars/{uuid4()}", headers=operator, json=car),
            409,
            "plate_exists",
        )

        move = edge.put(
            car_path,
            headers=operator,
            json=car | {"position": {"lat": 55, "lon": 38}},
        )
        assert move.status_code == 200
        assert move.json()["position"] == {"lat": 55, "lon": 38}
        terms_path = f"/internal/v1/cars/{car_id}/rental-terms"
        terms = fleet.get(terms_path, headers=rental()).raise_for_status().json()
        assert terms["pickup_district"] is None

        updated_tariff = tariff | {"wait_kopecks_per_min": 360}
        update = edge.put(tariff_path, headers=operator, json=updated_tariff)
        assert update.status_code == 200
        assert update.json() == updated_tariff | {"tariff_id": str(tariff_id)}
        fleet_db.execute(
            """
            UPDATE cars SET occupied = true, rental_version = 1,
                            position = ST_Point(37.42, 55.965, 4326),
                            position_observed_at = now()
            WHERE car_id = %s
            """,
            (car_id,),
        )
        disabled = edge.put(car_path, headers=operator, json=car | {"enabled": False})
        assert disabled.status_code == 200
        state = disabled.json()
        assert state["position"] == {"lat": 55.965, "lon": 37.42}
        assert state["occupied"] is True
        assert state["enabled"] is False
        assert (
            state
            in edge.get("/operator/cars", headers=operator)
            .raise_for_status()
            .json()["items"]
        )
        assert (
            update.json()
            in edge.get("/operator/tariffs", headers=operator)
            .raise_for_status()
            .json()["items"]
        )
        terms = fleet.get(terms_path, headers=rental()).raise_for_status().json()
        assert terms == {
            "enabled": False,
            "tariff": update.json(),
            "pickup_district": "Химки",
        }
        error(
            fleet.get(f"/internal/v1/cars/{uuid4()}/rental-terms", headers=rental()),
            404,
            "not_found",
        )
    finally:
        fleet_db.execute("DELETE FROM cars WHERE car_id = %s", (car_id,))
        fleet_db.execute("DELETE FROM tariffs WHERE tariff_id = %s", (tariff_id,))


def test_zone_editing_and_inclusive_finish_check(
    edge: httpx.Client,
    driver: tuple[dict[str, Any], dict[str, str]],
    operator: dict[str, str],
    fleet: httpx.Client,
    fleet_db: Connection[tuple[Any, ...]],
) -> None:
    _, headers = driver
    listed = edge.get("/zones", headers=headers).raise_for_status().json()["items"]
    center = next(zone for zone in listed if zone["name"] == "Центр")
    path = "/internal/v1/zones/finish-check"

    def check(position: dict[str, Any], expected: str | None) -> None:
        sender = rental()
        response = fleet.post(path, headers=sender, json={"position": position})
        assert response.headers["X-Request-ID"] == sender["X-Request-ID"]
        assert response.raise_for_status().json() == {
            "allowed": expected is not None,
            "zone_id": expected,
        }

    check(CENTER, center["zone_id"])
    check(center["polygon"][0], center["zone_id"])
    check({"lat": 55.70, "lon": 37.61}, None)
    for name, lat, lon in (
        ("Шереметьево", 55.968, 37.415),
        ("МИРЭА", 55.6512, 37.412),
        ("МИРЭА", 55.6543, 37.4148),
        ("ВДНХ", 55.8225, 37.64),
        ("Парк Победы", 55.7337, 37.4922),
        ("Технопарк", 55.694, 37.664),
        ("Университет", 55.6924, 37.5327),
    ):
        expected = next(zone["zone_id"] for zone in listed if zone["name"] == name)
        check({"lat": lat, "lon": lon}, expected)
    check({"lat": 55.69, "lon": 37.61}, None)

    zone_id = UUID(int=1)
    zone_path = f"/operator/zones/{zone_id}"
    zone = {
        "name": "Тестовая зона",
        "district": "Тестовый район",
        "polygon": [
            {"lat": 55.74, "lon": 37.60},
            {"lat": 55.74, "lon": 37.63},
            {"lat": 55.77, "lon": 37.63},
            {"lat": 55.77, "lon": 37.60},
            {"lat": 55.74, "lon": 37.60},
        ],
        "enabled": False,
    }
    a, b, c, d, _ = zone["polygon"]
    try:
        error(
            edge.put(zone_path, headers=operator, json=zone | {"district": "  "}),
            422,
            "validation_error",
        )
        error(
            edge.put(
                zone_path,
                headers=operator,
                json=zone | {"polygon": [a, c, b, d, a]},
            ),
            422,
            "validation_error",
        )
        error(
            edge.put(
                zone_path,
                headers=operator,
                json=zone | {"polygon": [a, b, c, d]},
            ),
            422,
            "validation_error",
        )
        created = edge.put(zone_path, headers=operator, json=zone)
        assert created.status_code == 201
        assert created.json() == zone | {"zone_id": str(zone_id)}
        assert (
            created.json()
            in edge.get("/operator/zones", headers=operator)
            .raise_for_status()
            .json()["items"]
        )
        assert (
            created.json()
            not in edge.get("/zones", headers=headers)
            .raise_for_status()
            .json()["items"]
        )
        check(CENTER, center["zone_id"])
        fleet_db.execute(
            "UPDATE zones SET district = %s WHERE zone_id = %s",
            (" ", zone_id),
        )
        stored_zones = (
            edge.get("/operator/zones", headers=operator)
            .raise_for_status()
            .json()["items"]
        )
        stored_zone = next(
            item for item in stored_zones if item["zone_id"] == str(zone_id)
        )
        assert stored_zone["district"] == " "
        enabled = edge.put(zone_path, headers=operator, json=zone | {"enabled": True})
        assert enabled.status_code == 200
        assert enabled.json()["enabled"] is True
        check(CENTER, str(zone_id))
    finally:
        fleet_db.execute("DELETE FROM zones WHERE zone_id = %s", (zone_id,))


def test_fleet_requires_the_token_and_role_for_each_audience(
    fleet: httpx.Client,
) -> None:
    gateway = bearer(os.environ["AUTH_GW_FLEET_TOKEN"]) | {
        "X-User-ID": str(uuid4()),
        "X-User-Role": "client",
    }
    error(fleet.get("/zones"), 401, "unauthorized")
    error(fleet.get("/zones", headers=rental()), 403, "forbidden")
    error(fleet.get("/operator/cars", headers=gateway), 403, "forbidden")
    denied = fleet.post(
        "/internal/v1/zones/finish-check",
        headers=gateway,
        json={"position": CENTER},
    )
    error(denied, 403, "forbidden")


@pytest.fixture
def fleet() -> Iterator[httpx.Client]:
    with httpx.Client(base_url="http://fleet:8000", timeout=5) as client:
        yield client


def rental() -> dict[str, str]:
    return bearer(os.environ["RENTAL_FLEET_TOKEN"]) | {"X-Request-ID": str(uuid4())}
