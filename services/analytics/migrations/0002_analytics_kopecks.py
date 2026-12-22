from alembic import op

revision = "0002_analytics_kopecks"
down_revision = "0001_analytics"


def upgrade() -> None:
    op.execute("""
        ALTER TABLE trip_facts
            DROP CONSTRAINT trip_facts_total_kopecks_check,
            ALTER COLUMN total_kopecks TYPE bigint,
            ADD CONSTRAINT trip_facts_total_kopecks_check CHECK (total_kopecks >= 0);
        ALTER TABLE payment_facts
            DROP CONSTRAINT payment_facts_amount_kopecks_check,
            ALTER COLUMN amount_kopecks TYPE bigint,
            ADD CONSTRAINT payment_facts_amount_kopecks_check CHECK (amount_kopecks >= 0);
    """)


def downgrade() -> None:
    op.execute("""
        ALTER TABLE trip_facts
            DROP CONSTRAINT trip_facts_total_kopecks_check,
            ALTER COLUMN total_kopecks TYPE numeric,
            ADD CONSTRAINT trip_facts_total_kopecks_check CHECK (
                total_kopecks >= 0 AND scale(total_kopecks) = 0
                AND total_kopecks < 'Infinity'::numeric
            );
        ALTER TABLE payment_facts
            DROP CONSTRAINT payment_facts_amount_kopecks_check,
            ALTER COLUMN amount_kopecks TYPE numeric,
            ADD CONSTRAINT payment_facts_amount_kopecks_check CHECK (
                amount_kopecks >= 0 AND scale(amount_kopecks) = 0
                AND amount_kopecks < 'Infinity'::numeric
            );
    """)
