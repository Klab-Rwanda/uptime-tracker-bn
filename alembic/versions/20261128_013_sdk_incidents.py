"""Add project_id to incidents and allow SDK incidents without a monitor.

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
    op.execute(
        "ALTER TABLE incidents ADD COLUMN project_id UUID NULL "
        "REFERENCES projects(id) ON DELETE SET NULL"
    )
    op.execute("ALTER TABLE incidents ALTER COLUMN monitor_id DROP NOT NULL")
    op.execute(
        "CREATE INDEX incidents_project_idx ON incidents (organization_id, project_id)"
    )


def downgrade() -> None:
    op.execute("DROP INDEX incidents_project_idx")
    op.execute("ALTER TABLE incidents ALTER COLUMN monitor_id SET NOT NULL")
    op.execute("ALTER TABLE incidents DROP COLUMN project_id")
