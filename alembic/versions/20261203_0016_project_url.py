"""Add url to projects: the site a project's monitors check.

Revision ID: 20261203_0016
Revises: 20261202_0015
Create Date: 2026-12-03
"""

from alembic import op

revision = "20261203_0016"
down_revision = "20261202_0015"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # Nullable: existing projects stay valid without a URL
    op.execute("ALTER TABLE projects ADD COLUMN url VARCHAR(2048) NULL")


def downgrade() -> None:
    op.execute("ALTER TABLE projects DROP COLUMN url")
