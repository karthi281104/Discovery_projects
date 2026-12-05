"""Add distributed locks, source archival, field evidence, and immutable audit logs."""

from alembic import op
import sqlalchemy as sa

revision = "0012_p1_locking_provenance_audit"
down_revision = "0011_validation_gates_and_quarantine"
branch_labels = None
depends_on = None


def upgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)

    event_cols = {c["name"] for c in inspector.get_columns("events")}
    with op.batch_alter_table("events") as batch_op:
        if "last_checked_at" not in event_cols:
            batch_op.add_column(sa.Column("last_checked_at", sa.DateTime(timezone=True), nullable=True))
            batch_op.create_index("ix_events_last_checked_at", ["last_checked_at"], unique=False)

    ds_cols = {c["name"] for c in inspector.get_columns("discovery_sources")}
    with op.batch_alter_table("discovery_sources") as batch_op:
        if "extraction_method" not in ds_cols:
            batch_op.add_column(sa.Column("extraction_method", sa.String(length=40), server_default="html", nullable=True))
        if "reliability_score" not in ds_cols:
            batch_op.add_column(sa.Column("reliability_score", sa.Float(), server_default="1.0", nullable=False))
        if "robots_allowed" not in ds_cols:
            batch_op.add_column(sa.Column("robots_allowed", sa.Boolean(), server_default=sa.text("1"), nullable=False))
        if "is_archived" not in ds_cols:
            batch_op.add_column(sa.Column("is_archived", sa.Boolean(), server_default=sa.text("0"), nullable=False))
            batch_op.create_index("ix_discovery_sources_is_archived", ["is_archived"], unique=False)
        if "archived_at" not in ds_cols:
            batch_op.add_column(sa.Column("archived_at", sa.DateTime(timezone=True), nullable=True))

    op.create_table(
        "distributed_locks",
        sa.Column("lock_key", sa.String(length=160), nullable=False),
        sa.Column("owner_id", sa.String(length=120), nullable=False),
        sa.Column("acquired_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.PrimaryKeyConstraint("lock_key"),
    )
    op.create_index("ix_distributed_locks_expires_at", "distributed_locks", ["expires_at"], unique=False)

    op.create_table(
        "event_field_evidence",
        sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("event_id", sa.Integer(), nullable=False),
        sa.Column("event_source_id", sa.Integer(), nullable=True),
        sa.Column("field_name", sa.String(length=80), nullable=False),
        sa.Column("extracted_value", sa.Text(), nullable=False),
        sa.Column("source_url", sa.Text(), nullable=False),
        sa.Column("source_quote", sa.Text(), nullable=True),
        sa.Column("fetch_timestamp", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column("extraction_method", sa.String(length=60), server_default="html", nullable=False),
        sa.Column("confidence", sa.Float(), server_default="0.0", nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.ForeignKeyConstraint(["event_id"], ["events.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["event_source_id"], ["event_sources.id"], ondelete="SET NULL"),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index("ix_event_field_evidence_event_id", "event_field_evidence", ["event_id"], unique=False)
    op.create_index("ix_event_field_evidence_event_source_id", "event_field_evidence", ["event_source_id"], unique=False)
    op.create_index("ix_event_field_evidence_field_name", "event_field_evidence", ["field_name"], unique=False)

    op.create_table(
        "event_audit_logs",
        sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("event_id", sa.Integer(), nullable=False),
        sa.Column("actor_type", sa.String(length=40), server_default="system", nullable=False),
        sa.Column("actor_id", sa.String(length=160), nullable=True),
        sa.Column("action", sa.String(length=80), nullable=False),
        sa.Column("changed_fields", sa.JSON(), server_default="{}", nullable=False),
        sa.Column("previous_values", sa.JSON(), server_default="{}", nullable=False),
        sa.Column("new_values", sa.JSON(), server_default="{}", nullable=False),
        sa.Column("reason", sa.Text(), nullable=True),
        sa.Column("source_url", sa.Text(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.ForeignKeyConstraint(["event_id"], ["events.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index("ix_event_audit_logs_event_id", "event_audit_logs", ["event_id"], unique=False)
    op.create_index("ix_event_audit_logs_action", "event_audit_logs", ["action"], unique=False)
    op.create_index("ix_event_audit_logs_created_at", "event_audit_logs", ["created_at"], unique=False)

    op.create_table(
        "admin_audit_logs",
        sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("admin_email", sa.String(length=160), nullable=True),
        sa.Column("ip_address", sa.String(length=80), nullable=True),
        sa.Column("action", sa.String(length=80), nullable=False),
        sa.Column("target_type", sa.String(length=80), nullable=True),
        sa.Column("target_id", sa.String(length=120), nullable=True),
        sa.Column("details", sa.JSON(), server_default="{}", nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index("ix_admin_audit_logs_admin_email", "admin_audit_logs", ["admin_email"], unique=False)
    op.create_index("ix_admin_audit_logs_action", "admin_audit_logs", ["action"], unique=False)
    op.create_index("ix_admin_audit_logs_created_at", "admin_audit_logs", ["created_at"], unique=False)


def downgrade() -> None:
    op.drop_index("ix_admin_audit_logs_created_at", table_name="admin_audit_logs")
    op.drop_index("ix_admin_audit_logs_action", table_name="admin_audit_logs")
    op.drop_index("ix_admin_audit_logs_admin_email", table_name="admin_audit_logs")
    op.drop_table("admin_audit_logs")

    op.drop_index("ix_event_audit_logs_created_at", table_name="event_audit_logs")
    op.drop_index("ix_event_audit_logs_action", table_name="event_audit_logs")
    op.drop_index("ix_event_audit_logs_event_id", table_name="event_audit_logs")
    op.drop_table("event_audit_logs")

    op.drop_index("ix_event_field_evidence_field_name", table_name="event_field_evidence")
    op.drop_index("ix_event_field_evidence_event_source_id", table_name="event_field_evidence")
    op.drop_index("ix_event_field_evidence_event_id", table_name="event_field_evidence")
    op.drop_table("event_field_evidence")

    op.drop_index("ix_distributed_locks_expires_at", table_name="distributed_locks")
    op.drop_table("distributed_locks")

    with op.batch_alter_table("discovery_sources") as batch_op:
        batch_op.drop_index("ix_discovery_sources_is_archived")
        batch_op.drop_column("archived_at")
        batch_op.drop_column("is_archived")

    with op.batch_alter_table("events") as batch_op:
        batch_op.drop_index("ix_events_last_checked_at")
        batch_op.drop_column("last_checked_at")
