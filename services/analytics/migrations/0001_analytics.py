"""Витрина аренды и идентификаторы обработанных событий"""

from alembic import op

revision = "0001_analytics"
down_revision = None
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("""
        CREATE TABLE processed_events (
            event_id uuid PRIMARY KEY,
            processed_at timestamptz NOT NULL DEFAULT clock_timestamp()
        );
        CREATE TABLE booking_facts (
            booking_id uuid PRIMARY KEY,
            car_id uuid NOT NULL,
            created_at timestamptz NOT NULL,
            pickup_district text
        );
        CREATE TABLE trip_facts (
            trip_id uuid PRIMARY KEY,
            booking_id uuid UNIQUE NOT NULL,
            car_id uuid NOT NULL,
            started_at timestamptz NOT NULL,
            ended_at timestamptz NOT NULL CHECK (ended_at >= started_at),
            finish_zone_id uuid NOT NULL,
            total_kopecks numeric NOT NULL CHECK (
                total_kopecks >= 0 AND scale(total_kopecks) = 0 AND total_kopecks < 'Infinity'::numeric
            )
        );
        CREATE TABLE payment_facts (
            trip_id uuid PRIMARY KEY,
            payment_event_id uuid UNIQUE NOT NULL,
            paid_at timestamptz NOT NULL,
            amount_kopecks numeric NOT NULL CHECK (
                amount_kopecks >= 0 AND scale(amount_kopecks) = 0 AND amount_kopecks < 'Infinity'::numeric
            )
        );
        CREATE INDEX booking_facts_created_at ON booking_facts (created_at);
        CREATE INDEX trip_facts_ended_at ON trip_facts (ended_at);
        CREATE INDEX payment_facts_paid_at ON payment_facts (paid_at);
        GRANT SELECT ON booking_facts, trip_facts, payment_facts TO grafana;
    """)


def downgrade() -> None:
    op.drop_table("payment_facts")
    op.drop_table("trip_facts")
    op.drop_table("booking_facts")
    op.drop_table("processed_events")
