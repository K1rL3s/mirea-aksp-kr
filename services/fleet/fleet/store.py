from asyncio import timeout
from uuid import UUID

from psycopg import AsyncConnection
from sqlalchemy import Engine, text

from services.telematics import Telemetry

from .schemas import Occupancy

POINT = "ST_Point(:lon, :lat, 4326)"
TARIFF_FIELDS = "tariff_id, name, drive_kopecks_per_min, wait_kopecks_per_min"
TARIFF_OBJECT = """
    json_build_object(
        'tariff_id', t.tariff_id, 'name', t.name,
        'drive_kopecks_per_min', t.drive_kopecks_per_min,
        'wait_kopecks_per_min', t.wait_kopecks_per_min
    ) AS tariff
"""
CARS_JOIN = "cars AS c JOIN tariffs AS t ON t.tariff_id = c.tariff_id"
CAR_FIELDS = f"""
    c.car_id, c.plate, c.model, c.enabled, c.occupied,
    json_build_object(
        'lat', ST_Y(CAST(c.position AS geometry)),
        'lon', ST_X(CAST(c.position AS geometry))
    ) AS position,
    {TARIFF_OBJECT}
"""
ZONE_FIELDS = """
    zone_id, name, district, enabled,
    (
        SELECT json_agg(
            json_build_object('lat', ST_Y(vertex.geom), 'lon', ST_X(vertex.geom))
            ORDER BY vertex.path
        )
        FROM ST_DumpPoints(z.polygon) AS vertex
    ) AS polygon
"""
ZONE_AT = """
    FROM zones WHERE enabled AND ST_Covers(polygon, {point})
    ORDER BY zone_id LIMIT 1
"""


class PostgresFleet:
    def __init__(self, engine: Engine):
        self.engine = engine

    async def check(self) -> None:
        parameters = self.engine.url.translate_connect_args(
            username="user", database="dbname"
        )
        async with timeout(1.5):
            connection = await AsyncConnection.connect(**parameters)
            await connection.close()

    def nearby(self, lat: float, lon: float, radius_m: int):
        with self.engine.connect() as connection:
            return (
                connection.execute(
                    text(f"""
                    SELECT {CAR_FIELDS}, ST_Distance(c.position, search.point) AS distance_m
                    FROM {CARS_JOIN}
                    CROSS JOIN (SELECT CAST({POINT} AS geography) AS point) AS search
                    WHERE c.enabled AND NOT c.occupied
                      AND ST_DWithin(c.position, search.point, :radius_m)
                    ORDER BY distance_m, c.car_id
                """),
                    {"lat": lat, "lon": lon, "radius_m": radius_m},
                )
                .mappings()
                .all()
            )

    def cars(self):
        with self.engine.connect() as connection:
            return (
                connection.execute(
                    text(f"SELECT {CAR_FIELDS} FROM {CARS_JOIN} ORDER BY c.car_id")
                )
                .mappings()
                .all()
            )

    def tariffs(self):
        with self.engine.connect() as connection:
            return (
                connection.execute(
                    text(f"SELECT {TARIFF_FIELDS} FROM tariffs ORDER BY tariff_id")
                )
                .mappings()
                .all()
            )

    def zones(self, enabled_only: bool):
        condition = "WHERE enabled" if enabled_only else ""
        with self.engine.connect() as connection:
            return (
                connection.execute(
                    text(
                        f"SELECT {ZONE_FIELDS} FROM zones AS z {condition} ORDER BY zone_id"
                    )
                )
                .mappings()
                .all()
            )

    def put_car(self, fields: dict):
        return self._put(
            f"""
            INSERT INTO cars (car_id, plate, model, tariff_id, enabled, position)
            VALUES (:car_id, :plate, :model, :tariff_id, :enabled, {POINT})
            ON CONFLICT (car_id) DO NOTHING
            """,
            f"""
            UPDATE cars
            SET plate = :plate, model = :model, tariff_id = :tariff_id, enabled = :enabled,
                position = CASE WHEN position_observed_at IS NULL
                                THEN CAST({POINT} AS geography) ELSE position END
            WHERE car_id = :car_id
            """,
            f"SELECT {CAR_FIELDS} FROM {CARS_JOIN} WHERE c.car_id = :car_id",
            fields,
        )

    def put_tariff(self, fields: dict):
        return self._put(
            f"""
            INSERT INTO tariffs ({TARIFF_FIELDS})
            VALUES (:tariff_id, :name, :drive_kopecks_per_min, :wait_kopecks_per_min)
            ON CONFLICT (tariff_id) DO NOTHING
            """,
            """
            UPDATE tariffs
            SET name = :name, drive_kopecks_per_min = :drive_kopecks_per_min,
                wait_kopecks_per_min = :wait_kopecks_per_min
            WHERE tariff_id = :tariff_id
            """,
            f"SELECT {TARIFF_FIELDS} FROM tariffs WHERE tariff_id = :tariff_id",
            fields,
        )

    def put_zone(self, fields: dict):
        return self._put(
            """
            INSERT INTO zones (zone_id, name, district, enabled, polygon)
            VALUES (:zone_id, :name, :district, :enabled, ST_GeomFromText(:polygon, 4326))
            ON CONFLICT (zone_id) DO NOTHING
            """,
            """
            UPDATE zones
            SET name = :name, district = :district, enabled = :enabled,
                polygon = ST_GeomFromText(:polygon, 4326)
            WHERE zone_id = :zone_id
            """,
            f"SELECT {ZONE_FIELDS} FROM zones AS z WHERE zone_id = :zone_id",
            fields,
        )

    def rental_terms(self, car_id: UUID):
        zone_at_car = ZONE_AT.format(point="CAST(c.position AS geometry)")
        with self.engine.connect() as connection:
            return (
                connection.execute(
                    text(f"""
                    SELECT c.enabled, {TARIFF_OBJECT},
                           (SELECT district {zone_at_car}) AS pickup_district
                    FROM {CARS_JOIN} WHERE c.car_id = :car_id
                """),
                    {"car_id": car_id},
                )
                .mappings()
                .one_or_none()
            )

    def finish_zone(self, lat: float, lon: float) -> UUID | None:
        with self.engine.connect() as connection:
            return connection.execute(
                text("SELECT zone_id " + ZONE_AT.format(point=POINT)),
                {"lat": lat, "lon": lon},
            ).scalar_one_or_none()

    def _put(self, insert: str, update: str, select: str, fields: dict):
        with self.engine.begin() as connection:
            created = connection.execute(text(insert), fields).rowcount == 1
            if not created:
                connection.execute(text(update), fields)
            row = connection.execute(text(select), fields).mappings().one()
        return row, created

    def project_position(self, telemetry: Telemetry) -> None:
        with self.engine.begin() as connection:
            connection.execute(
                text(f"""
                    UPDATE cars SET position = CAST({POINT} AS geography),
                                    position_observed_at = :observed_at
                    WHERE car_id = :car_id AND (
                        position_observed_at IS NULL OR position_observed_at < :observed_at
                    )
                """),
                {
                    "car_id": telemetry.car_id,
                    "observed_at": telemetry.observed_at,
                    "lat": telemetry.position.lat,
                    "lon": telemetry.position.lon,
                },
            )

    def project_occupancy(self, event_id: UUID, occupancy: Occupancy | None) -> None:
        with self.engine.begin() as connection:
            inserted = connection.execute(
                text("""
                    INSERT INTO processed_events (event_id) VALUES (:event_id)
                    ON CONFLICT (event_id) DO NOTHING
                """),
                {"event_id": event_id},
            )
            if inserted.rowcount == 1 and occupancy is not None:
                connection.execute(
                    text("""
                        UPDATE cars SET occupied = :occupied, rental_version = :car_version
                        WHERE car_id = :car_id AND rental_version < :car_version
                    """),
                    {
                        "car_id": occupancy.car_id,
                        "car_version": occupancy.car_version,
                        "occupied": occupancy.occupied,
                    },
                )
