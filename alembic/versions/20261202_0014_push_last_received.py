"""Add last_push_at to monitors: when a push monitor's job last reported.

Revision ID: 20261202_0014
Revises: 20261128_0013
Create Date: 2026-12-02
"""

from alembic import op

revision = "20261202_0014"
down_revision = "20261128_0013"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("ALTER TABLE monitors ADD COLUMN last_push_at TIMESTAMPTZ NULL")


def downgrade() -> None:
    op.execute("ALTER TABLE monitors DROP COLUMN last_push_at")
