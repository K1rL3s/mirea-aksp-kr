from alembic import op

revision = "0001_rental"
down_revision = None


def upgrade() -> None:
    op.execute("""
        CREATE TABLE bookings (
            booking_id uuid PRIMARY KEY,
            user_id uuid NOT NULL,
            car_id uuid NOT NULL,
            status text NOT NULL CHECK (status IN ('active', 'cancelled', 'expired', 'used')),
            created_at timestamptz NOT NULL,
            expires_at timestamptz NOT NULL CHECK (expires_at > created_at),
            pickup_district text,
            tariff_id uuid NOT NULL,
            drive_kopecks_per_min bigint NOT NULL CHECK (drive_kopecks_per_min >= 0),
            wait_kopecks_per_min bigint NOT NULL CHECK (wait_kopecks_per_min >= 0)
        )
        """)
    op.execute("""
        CREATE INDEX ix_bookings_active_expiry ON bookings (expires_at)
        WHERE status = 'active'
        """)
    op.execute("""
        CREATE TABLE active_rentals (
            booking_id uuid PRIMARY KEY REFERENCES bookings (booking_id),
            car_id uuid NOT NULL UNIQUE,
            user_id uuid NOT NULL UNIQUE
        )
        """)
    op.execute("""
        CREATE TABLE car_versions (
            car_id uuid PRIMARY KEY,
            car_version bigint NOT NULL CHECK (car_version > 0)
        )
        """)
    op.execute("""
        CREATE TABLE trips (
            trip_id uuid PRIMARY KEY,
            booking_id uuid NOT NULL UNIQUE REFERENCES bookings (booking_id),
            status text NOT NULL CHECK (status IN ('driving', 'waiting', 'finished')),
            started_at timestamptz NOT NULL,
            ended_at timestamptz CHECK (ended_at >= started_at),
            total_kopecks bigint CHECK (total_kopecks >= 0),
            finish_zone_id uuid,
            CHECK ((status = 'finished' AND num_nonnulls(ended_at, total_kopecks, finish_zone_id) = 3)
                OR (status != 'finished' AND num_nonnulls(ended_at, total_kopecks, finish_zone_id) = 0))
        )
        """)
    op.execute("""
        CREATE TABLE trip_segments (
            trip_id uuid NOT NULL REFERENCES trips (trip_id),
            segment_no integer NOT NULL CHECK (segment_no > 0),
            mode text NOT NULL CHECK (mode IN ('driving', 'waiting')),
            started_at timestamptz NOT NULL,
            ended_at timestamptz CHECK (ended_at >= started_at),
            PRIMARY KEY (trip_id, segment_no)
        )
        """)
    op.execute("""
        CREATE UNIQUE INDEX uq_trip_open_segment ON trip_segments (trip_id)
        WHERE ended_at IS NULL
        """)
    op.execute("""
        CREATE TABLE payments (
            trip_id uuid PRIMARY KEY REFERENCES trips (trip_id),
            status text NOT NULL CHECK (status IN ('pending', 'paid')),
            amount_kopecks bigint NOT NULL CHECK (amount_kopecks >= 0),
            payment_event_id uuid UNIQUE,
            paid_at timestamptz,
            CHECK ((status = 'paid' AND num_nonnulls(payment_event_id, paid_at) = 2)
                OR (status = 'pending' AND num_nonnulls(payment_event_id, paid_at) = 0))
        )
        """)
    op.execute("""
        CREATE TABLE request_operations (
            user_id uuid NOT NULL,
            method text NOT NULL,
            path text NOT NULL,
            idempotency_key uuid NOT NULL,
            request_body jsonb NOT NULL,
            response_status integer,
            response_body jsonb,
            command_id uuid UNIQUE,
            command_body jsonb,
            finish_zone_id uuid,
            PRIMARY KEY (user_id, method, path, idempotency_key),
            CHECK ((response_status IS NULL) = (response_body IS NULL)),
            CHECK ((command_id IS NULL) = (command_body IS NULL))
        )
        """)
    op.execute("""
        CREATE TABLE outbox_events (
            event_id uuid PRIMARY KEY,
            subject text NOT NULL,
            body jsonb NOT NULL,
            occurred_at timestamptz NOT NULL,
            published_at timestamptz
        )
        """)
    op.execute("""
        CREATE INDEX ix_outbox_unpublished ON outbox_events (occurred_at, event_id)
        WHERE published_at IS NULL
        """)


def downgrade() -> None:
    for table in (
        "outbox_events",
        "request_operations",
        "payments",
        "trip_segments",
        "trips",
        "car_versions",
        "active_rentals",
        "bookings",
    ):
        op.drop_table(table)
