from alembic import op

revision = "0003_rental_kopecks"
down_revision = "0002_rental_amounts"

MONEY_COLUMNS = {
    "bookings": ("drive_kopecks_per_min", "wait_kopecks_per_min"),
    "trips": ("total_kopecks",),
    "payments": ("amount_kopecks",),
}


def upgrade() -> None:
    for table, columns in MONEY_COLUMNS.items():
        for column in columns:
            op.execute(f"""
                ALTER TABLE {table}
                DROP CONSTRAINT {table}_{column}_whole,
                ALTER COLUMN {column} TYPE bigint
                """)


def downgrade() -> None:
    for table, columns in MONEY_COLUMNS.items():
        for column in columns:
            op.execute(f"""
                ALTER TABLE {table}
                ALTER COLUMN {column} TYPE numeric,
                ADD CONSTRAINT {table}_{column}_whole
                    CHECK (scale({column}) = 0 AND {column} < 'Infinity'::numeric)
                """)
