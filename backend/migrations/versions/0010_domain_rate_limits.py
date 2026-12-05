"""Add domain_rate_limits table for cross-worker domain rate limiting

Revision ID: 0010_domain_rate_limits
Revises: 0009_autonomous_state_contracts
Create Date: 2026-12-05
"""
from alembic import op
import sqlalchemy as sa

revision = "0010_domain_rate_limits"
down_revision = "0009_autonomous_state_contracts"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "domain_rate_limits",
        sa.Column("domain", sa.String(length=255), primary_key=True),
        sa.Column("next_allowed_at", sa.Float(), nullable=False, server_default="0.0"),
        sa.Column("crawl_delay", sa.Float(), nullable=True),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
    )


def downgrade():
    op.drop_table("domain_rate_limits")

