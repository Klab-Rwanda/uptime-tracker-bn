"""Platform admin: suspended organizations and the admin activity log.

Revision ID: 20261202_0015
Revises: 20261202_0014
Create Date: 2026-12-02
"""

from alembic import op

revision = "20261202_0015"
down_revision = "20261202_0014"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("ALTER TABLE organizations ADD COLUMN suspended_at TIMESTAMPTZ NULL")
    op.execute("ALTER TABLE organizations ADD COLUMN suspended_reason VARCHAR(500) NULL")
    op.execute(
        """CREATE TABLE admin_actions (
            id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
            actor_user_id UUID NULL REFERENCES users(id) ON DELETE SET NULL,
            action VARCHAR(64) NOT NULL,
            target_type VARCHAR(32) NOT NULL,
            target_id UUID NULL,
            details JSONB NOT NULL,
            request_id VARCHAR(64) NULL,
            created_at TIMESTAMPTZ NOT NULL DEFAULT now()
        )"""
    )
    op.execute("CREATE INDEX admin_actions_created_idx ON admin_actions (created_at)")


def downgrade() -> None:
    op.execute("DROP TABLE admin_actions")
    op.execute("ALTER TABLE organizations DROP COLUMN suspended_reason")
    op.execute("ALTER TABLE organizations DROP COLUMN suspended_at")
