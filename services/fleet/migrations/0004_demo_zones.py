"""Границы семи демонстрационных зон завершения поездки"""

import json
from pathlib import Path

from alembic import op
from sqlalchemy import text

revision = "0004_demo_zones"
down_revision = "0003_fleet_kopecks"

ORIGINAL = {
    "00000000-0000-4000-8000-000000000301": "POLYGON((37.50 55.70,37.72 55.70,37.72 55.80,37.50 55.80,37.50 55.70))",
    "00000000-0000-4000-8000-000000000302": "POLYGON((37.40 55.96,37.44 55.96,37.44 55.98,37.42 55.97,37.40 55.98,37.40 55.96))",
}


def upgrade() -> None:
    for zone in demo_zones():
        if zone["original"]:
            op.get_bind().execute(
                text("""
                    UPDATE zones SET polygon = ST_GeomFromGeoJSON(:geometry)
                    WHERE zone_id = :id AND name = :name AND district = :district
                      AND ST_Equals(polygon, ST_GeomFromText(:original, 4326))
                """),
                zone,
            )
        else:
            op.get_bind().execute(
                text("""
                    INSERT INTO zones (zone_id, name, district, enabled, polygon)
                    VALUES (:id, :name, :district, true, ST_GeomFromGeoJSON(:geometry))
                    ON CONFLICT (zone_id) DO NOTHING
                """),
                zone,
            )


def downgrade() -> None:
    for zone in demo_zones():
        if zone["original"]:
            op.get_bind().execute(
                text("""
                    UPDATE zones SET polygon = ST_GeomFromText(:original, 4326)
                    WHERE zone_id = :id AND name = :name AND district = :district
                      AND ST_Equals(polygon, ST_GeomFromGeoJSON(:geometry))
                """),
                zone,
            )
        else:
            op.get_bind().execute(
                text("""
                    DELETE FROM zones
                    WHERE zone_id = :id AND name = :name AND district = :district
                      AND enabled AND ST_Equals(polygon, ST_GeomFromGeoJSON(:geometry))
                """),
                zone,
            )


def demo_zones() -> list[dict[str, str | None]]:
    path = Path(__file__).with_name("0004_zones.geojson")
    return [
        {
            **feature["properties"],
            "id": feature["id"],
            "geometry": json.dumps(feature["geometry"]),
            "original": ORIGINAL.get(feature["id"]),
        }
        for feature in json.loads(path.read_text(encoding="utf-8"))["features"]
    ]
