"""Add push_token to monitors table.

Revision ID: 20261128_0013
Revises: 20261127_0012
Create Date: 2026-11-28
"""

from alembic import op

revision = "20261128_0013"
down_revision = "20261127_0012"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(
        "ALTER TABLE monitors ADD COLUMN push_token VARCHAR(64) NULL UNIQUE"
    )
    op.execute(
        "CREATE INDEX monitors_push_token_idx ON monitors (push_token) WHERE push_token IS NOT NULL"
    )


def downgrade() -> None:
    op.execute("DROP INDEX IF EXISTS monitors_push_token_idx")
    op.execute("ALTER TABLE monitors DROP COLUMN push_token")
