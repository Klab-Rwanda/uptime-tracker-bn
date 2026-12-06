"""Allow SDK incidents to be attributed directly to a project.

Revision ID: 20261206_0017
Revises: 20261203_0016
Create Date: 2026-12-06
"""

import sqlalchemy as sa

from alembic import op

revision = "20261206_0017"
down_revision = "20261203_0016"
branch_labels = None
depends_on = None


def upgrade() -> None:
    with op.batch_alter_table("incidents") as batch_op:
        batch_op.add_column(sa.Column("project_id", sa.Uuid(as_uuid=True), nullable=True))
        batch_op.alter_column(
            "monitor_id",
            existing_type=sa.Uuid(as_uuid=True),
            nullable=True,
        )
        batch_op.create_foreign_key(
            "fk_incidents_project_id_projects",
            "projects",
            ["project_id"],
            ["id"],
            ondelete="SET NULL",
        )

    op.create_index(
        "incidents_one_active_per_project",
        "incidents",
        ["project_id"],
        unique=True,
        postgresql_where=sa.text(
            "monitor_id IS NULL AND project_id IS NOT NULL AND status <> 'resolved'"
        ),
        sqlite_where=sa.text(
            "monitor_id IS NULL AND project_id IS NOT NULL AND status <> 'resolved'"
        ),
    )
    op.create_index(
        "incidents_project_idx",
        "incidents",
        ["organization_id", "project_id"],
    )


def downgrade() -> None:
    connection = op.get_bind()
    has_sdk_incidents = connection.execute(
        sa.text("SELECT 1 FROM incidents WHERE monitor_id IS NULL LIMIT 1")
    ).first()
    if has_sdk_incidents:
        raise RuntimeError(
            "Cannot downgrade while SDK incidents without monitors exist"
        )

    op.drop_index("incidents_project_idx", table_name="incidents")
    op.drop_index("incidents_one_active_per_project", table_name="incidents")
    with op.batch_alter_table("incidents") as batch_op:
        batch_op.drop_constraint("fk_incidents_project_id_projects", type_="foreignkey")
        batch_op.drop_column("project_id")
        batch_op.alter_column(
            "monitor_id",
            existing_type=sa.Uuid(as_uuid=True),
            nullable=False,
        )
