"""Add VerifiedOrganizer table and Event validation evidence / quarantine columns."""

from alembic import op
import sqlalchemy as sa

revision = "0011_validation_gates_and_quarantine"
down_revision = "0010_domain_rate_limits"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "verified_organizers",
        sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("name", sa.String(length=220), nullable=False),
        sa.Column("normalized_name", sa.String(length=220), nullable=False),
        sa.Column("domain", sa.String(length=255), nullable=True),
        sa.Column("category", sa.String(length=80), server_default="institution", nullable=False),
        sa.Column("is_tamil_nadu", sa.Boolean(), server_default=sa.text("1"), nullable=False),
        sa.Column("trust_score", sa.Float(), server_default="1.0", nullable=False),
        sa.Column("is_active", sa.Boolean(), server_default=sa.text("1"), nullable=False),
        sa.Column("notes", sa.Text(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("domain"),
    )
    op.create_index("ix_verified_organizers_normalized_name", "verified_organizers", ["normalized_name"], unique=False)
    op.create_index("ix_verified_organizers_domain", "verified_organizers", ["domain"], unique=True)

    with op.batch_alter_table("events") as batch_op:
        batch_op.add_column(sa.Column("validation_evidence", sa.JSON(), server_default="{}", nullable=False))
        batch_op.add_column(sa.Column("quarantine_reason", sa.Text(), nullable=True))
        batch_op.add_column(sa.Column("recheck_attempts", sa.Integer(), server_default="0", nullable=False))
        batch_op.add_column(sa.Column("next_recheck_at", sa.DateTime(timezone=True), nullable=True))
        batch_op.add_column(sa.Column("last_recheck_at", sa.DateTime(timezone=True), nullable=True))
        batch_op.create_index("ix_events_next_recheck_at", ["next_recheck_at"], unique=False)


def downgrade() -> None:
    with op.batch_alter_table("events") as batch_op:
        batch_op.drop_index("ix_events_next_recheck_at")
        batch_op.drop_column("last_recheck_at")
        batch_op.drop_column("next_recheck_at")
        batch_op.drop_column("recheck_attempts")
        batch_op.drop_column("quarantine_reason")
        batch_op.drop_column("validation_evidence")

    op.drop_index("ix_verified_organizers_domain", table_name="verified_organizers")
    op.drop_index("ix_verified_organizers_normalized_name", table_name="verified_organizers")
    op.drop_table("verified_organizers")

