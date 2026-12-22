"""Таблицы пользователей и водительских удостоверений"""

import sqlalchemy as sa
from alembic import op

revision = "0001_access"
down_revision = None
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "users",
        sa.Column("user_id", sa.Uuid(), primary_key=True),
        sa.Column("email", sa.Text(), nullable=False),
        sa.Column("password_hash", sa.Text(), nullable=False),
        sa.Column("role", sa.Text(), nullable=False),
        sa.UniqueConstraint("email", name="uq_users_email"),
        sa.CheckConstraint("role IN ('client', 'operator')", name="ck_users_role"),
    )
    op.create_table(
        "driver_licenses",
        sa.Column(
            "user_id",
            sa.Uuid(),
            sa.ForeignKey("users.user_id"),
            primary_key=True,
        ),
        sa.Column("number", sa.String(10), nullable=False),
        sa.Column("expires_on", sa.Date(), nullable=False),
        sa.Column("status", sa.Text(), nullable=False),
        sa.UniqueConstraint("number", name="uq_driver_licenses_number"),
        sa.CheckConstraint(
            "status IN ('pending', 'verified')",
            name="ck_driver_licenses_status",
        ),
        sa.CheckConstraint("number ~ '^[0-9]{10}$'", name="ck_driver_licenses_number"),
    )


def downgrade() -> None:
    op.drop_table("driver_licenses")
    op.drop_table("users")
