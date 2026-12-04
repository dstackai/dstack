"""Add endpoint controller tables

Revision ID: a7c3e9f1b2d4
Revises: e4a1c9f2b7d3
Create Date: 2026-12-04 14:00:00.000000+00:00

"""

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision = "a7c3e9f1b2d4"
down_revision = "e4a1c9f2b7d3"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "endpoint_slots",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("project_id", sa.Uuid(), nullable=False),
        sa.Column("gateway_id", sa.Uuid(), nullable=True),
        sa.Column("hostname", sa.String(length=255), nullable=False),
        sa.Column("pool", sa.String(length=100), nullable=False),
        sa.Column("state", sa.String(length=32), nullable=False),
        sa.Column("generation", sa.Integer(), nullable=False),
        sa.Column("route_revision", sa.Integer(), nullable=False),
        sa.Column("auth_epoch", sa.Integer(), nullable=False),
        sa.Column("owner_session_id", sa.Uuid(), nullable=True),
        sa.Column("owner_run_id", sa.Uuid(), nullable=True),
        sa.Column("owner_job_id", sa.Uuid(), nullable=True),
        sa.Column("replica_group", sa.Integer(), nullable=True),
        sa.Column("replica_index", sa.Integer(), nullable=True),
        sa.Column("desired_target", sa.Text(), nullable=True),
        sa.Column("desired_action", sa.String(length=32), nullable=False),
        sa.Column("drain_deadline_at", sa.DateTime(), nullable=True),
        sa.Column("quarantine_until", sa.DateTime(), nullable=True),
        sa.Column("reserved_until", sa.DateTime(), nullable=True),
        sa.Column("last_error", sa.Text(), nullable=True),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("updated_at", sa.DateTime(), nullable=False),
        sa.ForeignKeyConstraint(["gateway_id"], ["gateways.id"], ondelete="SET NULL"),
        sa.ForeignKeyConstraint(["project_id"], ["projects.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("hostname"),
    )
    op.create_index(
        "ix_endpoint_slots_project_state", "endpoint_slots", ["project_id", "state"]
    )
    op.create_index("ix_endpoint_slots_pool_state", "endpoint_slots", ["pool", "state"])
    op.create_index("ix_endpoint_slots_owner_run", "endpoint_slots", ["owner_run_id"])

    op.create_table(
        "endpoint_bindings",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("endpoint_id", sa.Uuid(), nullable=False),
        sa.Column("generation", sa.Integer(), nullable=False),
        sa.Column("session_id", sa.Uuid(), nullable=False),
        sa.Column("run_id", sa.Uuid(), nullable=False),
        sa.Column("job_id", sa.Uuid(), nullable=True),
        sa.Column("replica_group", sa.Integer(), nullable=True),
        sa.Column("replica_index", sa.Integer(), nullable=True),
        sa.Column("bound_at", sa.DateTime(), nullable=False),
        sa.Column("released_at", sa.DateTime(), nullable=True),
        sa.Column("release_reason", sa.String(length=255), nullable=True),
        sa.ForeignKeyConstraint(["endpoint_id"], ["endpoint_slots.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(
        "ix_endpoint_bindings_endpoint_gen",
        "endpoint_bindings",
        ["endpoint_id", "generation"],
    )

    op.create_table(
        "endpoint_route_acks",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("endpoint_id", sa.Uuid(), nullable=False),
        sa.Column("gateway_replica_id", sa.Uuid(), nullable=False),
        sa.Column("gateway_boot_id", sa.Uuid(), nullable=False),
        sa.Column("generation", sa.Integer(), nullable=False),
        sa.Column("route_revision", sa.Integer(), nullable=False),
        sa.Column("status", sa.String(length=32), nullable=False),
        sa.Column("route_hash", sa.String(length=128), nullable=True),
        sa.Column("active_connections", sa.Integer(), nullable=False),
        sa.Column("acked_at", sa.DateTime(), nullable=False),
        sa.ForeignKeyConstraint(["endpoint_id"], ["endpoint_slots.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(
        "ix_endpoint_route_acks_lookup",
        "endpoint_route_acks",
        ["endpoint_id", "generation", "route_revision", "gateway_replica_id"],
    )

    op.create_table(
        "endpoint_idempotency",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("project_id", sa.Uuid(), nullable=False),
        sa.Column("idempotency_key", sa.String(length=255), nullable=False),
        sa.Column("request_hash", sa.String(length=128), nullable=False),
        sa.Column("response_json", sa.Text(), nullable=False),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("expires_at", sa.DateTime(), nullable=False),
        sa.ForeignKeyConstraint(["project_id"], ["projects.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint(
            "project_id", "idempotency_key", name="uq_endpoint_idempotency"
        ),
    )


def downgrade() -> None:
    op.drop_table("endpoint_idempotency")
    op.drop_index("ix_endpoint_route_acks_lookup", table_name="endpoint_route_acks")
    op.drop_table("endpoint_route_acks")
    op.drop_index("ix_endpoint_bindings_endpoint_gen", table_name="endpoint_bindings")
    op.drop_table("endpoint_bindings")
    op.drop_index("ix_endpoint_slots_owner_run", table_name="endpoint_slots")
    op.drop_index("ix_endpoint_slots_pool_state", table_name="endpoint_slots")
    op.drop_index("ix_endpoint_slots_project_state", table_name="endpoint_slots")
    op.drop_table("endpoint_slots")
