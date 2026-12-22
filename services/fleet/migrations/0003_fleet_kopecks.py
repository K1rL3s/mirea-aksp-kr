from alembic import op

revision = "0003_fleet_kopecks"
down_revision = "0002_processed_events"


def upgrade() -> None:
    op.execute("""
        ALTER TABLE tariffs
            DROP CONSTRAINT tariffs_drive_kopecks_per_min_check,
            ALTER COLUMN drive_kopecks_per_min TYPE bigint,
            ADD CONSTRAINT tariffs_drive_kopecks_per_min_check CHECK (drive_kopecks_per_min >= 0);
        ALTER TABLE tariffs
            DROP CONSTRAINT tariffs_wait_kopecks_per_min_check,
            ALTER COLUMN wait_kopecks_per_min TYPE bigint,
            ADD CONSTRAINT tariffs_wait_kopecks_per_min_check CHECK (wait_kopecks_per_min >= 0);
    """)


def downgrade() -> None:
    op.execute("""
        ALTER TABLE tariffs
            DROP CONSTRAINT tariffs_drive_kopecks_per_min_check,
            ALTER COLUMN drive_kopecks_per_min TYPE numeric,
            ADD CONSTRAINT tariffs_drive_kopecks_per_min_check CHECK (
                drive_kopecks_per_min >= 0 AND scale(drive_kopecks_per_min) = 0
                AND drive_kopecks_per_min < 'Infinity'::numeric
            );
        ALTER TABLE tariffs
            DROP CONSTRAINT tariffs_wait_kopecks_per_min_check,
            ALTER COLUMN wait_kopecks_per_min TYPE numeric,
            ADD CONSTRAINT tariffs_wait_kopecks_per_min_check CHECK (
                wait_kopecks_per_min >= 0 AND scale(wait_kopecks_per_min) = 0
                AND wait_kopecks_per_min < 'Infinity'::numeric
            );
    """)
