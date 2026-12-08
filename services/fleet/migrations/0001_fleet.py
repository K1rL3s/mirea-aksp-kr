"""Таблицы автопарка и демонстрационные данные"""

from alembic import op

revision = "0001_fleet"
down_revision = None
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("""
        CREATE TABLE tariffs (
            tariff_id uuid PRIMARY KEY,
            name text NOT NULL,
            drive_kopecks_per_min numeric NOT NULL CHECK (
                drive_kopecks_per_min >= 0 AND scale(drive_kopecks_per_min) = 0
                AND drive_kopecks_per_min < 'Infinity'::numeric
            ),
            wait_kopecks_per_min numeric NOT NULL CHECK (
                wait_kopecks_per_min >= 0 AND scale(wait_kopecks_per_min) = 0
                AND wait_kopecks_per_min < 'Infinity'::numeric
            )
        )
    """)
    op.execute("""
        CREATE TABLE cars (
            car_id uuid PRIMARY KEY,
            plate text NOT NULL CONSTRAINT uq_cars_plate UNIQUE,
            model text NOT NULL,
            tariff_id uuid NOT NULL CONSTRAINT fk_cars_tariff REFERENCES tariffs,
            enabled boolean NOT NULL,
            occupied boolean NOT NULL DEFAULT false,
            rental_version bigint NOT NULL DEFAULT 0,
            position geography(Point, 4326) NOT NULL,
            position_observed_at timestamptz
        )
    """)
    op.create_index("ix_cars_position", "cars", ["position"], postgresql_using="gist")
    op.execute("""
        CREATE TABLE zones (
            zone_id uuid PRIMARY KEY,
            name text NOT NULL,
            district text NOT NULL CHECK (district <> ''),
            enabled boolean NOT NULL,
            polygon geometry(Polygon, 4326) NOT NULL,
            CONSTRAINT ck_zones_polygon CHECK (NOT ST_IsEmpty(polygon) AND ST_IsValid(polygon))
        )
    """)
    op.create_index("ix_zones_polygon", "zones", ["polygon"], postgresql_using="gist")
    op.execute("""
        INSERT INTO tariffs (tariff_id, name, drive_kopecks_per_min, wait_kopecks_per_min)
        VALUES
            ('00000000-0000-4000-8000-000000000101', 'Эконом', 1190, 450),
            ('00000000-0000-4000-8000-000000000102', 'Комфорт', 1550, 590)
    """)
    op.execute("""
        INSERT INTO cars (car_id, plate, model, tariff_id, enabled, position)
        VALUES
            ('00000000-0000-4000-8000-000000000201', 'А123ВС777', 'Kia Rio',
             '00000000-0000-4000-8000-000000000101', true, ST_Point(37.6173, 55.7558, 4326)),
            ('00000000-0000-4000-8000-000000000202', 'В456ЕК799', 'Hyundai Solaris',
             '00000000-0000-4000-8000-000000000101', true, ST_Point(37.4120, 55.6512, 4326)),
            ('00000000-0000-4000-8000-000000000203', 'Е789КМ797', 'Skoda Octavia',
             '00000000-0000-4000-8000-000000000102', true, ST_Point(37.4150, 55.9680, 4326)),
            ('00000000-0000-4000-8000-000000000204', 'К321МН777', 'Kia Rio',
             '00000000-0000-4000-8000-000000000101', true, ST_Point(37.6400, 55.7600, 4326))
    """)
    op.execute("""
        INSERT INTO zones (zone_id, name, district, enabled, polygon)
        VALUES
            ('00000000-0000-4000-8000-000000000301', 'Центр', 'Центральный', true,
             ST_GeomFromText('POLYGON((37.50 55.70,37.72 55.70,37.72 55.80,37.50 55.80,37.50 55.70))', 4326)),
            ('00000000-0000-4000-8000-000000000302', 'Шереметьево', 'Химки', true,
             ST_GeomFromText('POLYGON((37.40 55.96,37.44 55.96,37.44 55.98,37.42 55.97,37.40 55.98,37.40 55.96))', 4326))
    """)


def downgrade() -> None:
    op.drop_table("zones")
    op.drop_table("cars")
    op.drop_table("tariffs")
