"""Store full SDK error and log events.

Revision ID: 20261214_0018
Revises: 20261206_0017
Create Date: 2026-12-14
"""

import sqlalchemy as sa

from alembic import op

revision = "20261214_0018"
down_revision = "20261206_0017"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "sdk_events",
        sa.Column("id", sa.Uuid(as_uuid=True), nullable=False),
        sa.Column("organization_id", sa.Uuid(as_uuid=True), nullable=False),
        sa.Column("project_id", sa.Uuid(as_uuid=True), nullable=False),
        sa.Column("incident_id", sa.Uuid(as_uuid=True), nullable=True),
        sa.Column("environment", sa.String(length=50), nullable=False),
        sa.Column("app_version", sa.String(length=50), nullable=True),
        sa.Column("event_type", sa.String(length=50), nullable=False),
        sa.Column("level", sa.String(length=50), nullable=False),
        sa.Column("message", sa.Text(), nullable=False),
        sa.Column("exception_type", sa.String(length=255), nullable=True),
        sa.Column("stack_trace", sa.Text(), nullable=True),
        sa.Column("feature", sa.String(length=255), nullable=True),
        sa.Column("context", sa.Text(), nullable=True),
        sa.Column("occurred_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.ForeignKeyConstraint(
            ["organization_id"], ["organizations.id"], ondelete="CASCADE"
        ),
        sa.ForeignKeyConstraint(
            ["project_id"], ["projects.id"], ondelete="CASCADE"
        ),
        sa.ForeignKeyConstraint(
            ["incident_id"], ["incidents.id"], ondelete="SET NULL"
        ),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(
        "sdk_events_project_occurred_idx",
        "sdk_events",
        ["project_id", "occurred_at"],
    )
    op.create_index(
        "sdk_events_org_occurred_idx",
        "sdk_events",
        ["organization_id", "occurred_at"],
    )
    op.create_index("sdk_events_incident_idx", "sdk_events", ["incident_id"])


def downgrade() -> None:
    op.drop_index("sdk_events_incident_idx", table_name="sdk_events")
    op.drop_index("sdk_events_org_occurred_idx", table_name="sdk_events")
    op.drop_index("sdk_events_project_occurred_idx", table_name="sdk_events")
    op.drop_table("sdk_events")
