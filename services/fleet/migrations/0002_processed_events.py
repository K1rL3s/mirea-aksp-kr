"""Идентификаторы обработанных событий аренды"""

from alembic import op

revision = "0002_processed_events"
down_revision = "0001_fleet"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("""
        CREATE TABLE processed_events (
            event_id uuid PRIMARY KEY,
            processed_at timestamptz NOT NULL DEFAULT clock_timestamp()
        )
    """)


def downgrade() -> None:
    op.drop_table("processed_events")
