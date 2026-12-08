"""Add Direct-Origin endpoint tables

Revision ID: b8d4f0a2c6e1
Revises: a7c3e9f1b2d4
Create Date: 2026-12-08 12:47:00.000000+00:00

"""

import sqlalchemy as sa
from alembic import op

revision = "b8d4f0a2c6e1"
down_revision = "a7c3e9f1b2d4"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "direct_origin_machines",
        sa.Column("machine_id", sa.String(length=255), nullable=False),
        sa.Column("provider", sa.String(length=64), nullable=False),
        sa.Column("public_ipv4", sa.String(length=64), nullable=True),
        sa.Column("public_ipv6", sa.String(length=64), nullable=True),
        sa.Column("ingress_type", sa.String(length=32), nullable=False),
        sa.Column("direct_origin_capable", sa.Boolean(), nullable=False),
        sa.Column("capabilities_json", sa.Text(), nullable=False),
        sa.Column("agent_token_hash", sa.String(length=128), nullable=True),
        sa.Column("last_agent_heartbeat", sa.DateTime(), nullable=True),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("updated_at", sa.DateTime(), nullable=False),
        sa.PrimaryKeyConstraint("machine_id"),
    )

    op.create_table(
        "direct_endpoints",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("project_id", sa.Uuid(), nullable=False),
        sa.Column("hostname", sa.String(length=255), nullable=False),
        sa.Column("state", sa.String(length=32), nullable=False),
        sa.Column("generation", sa.Integer(), nullable=False),
        sa.Column("route_revision", sa.Integer(), nullable=False),
        sa.Column("deployment_session_id", sa.Uuid(), nullable=True),
        sa.Column("owner_kind", sa.String(length=32), nullable=True),
        sa.Column("owner_run_id", sa.Uuid(), nullable=True),
        sa.Column("owner_job_id", sa.Uuid(), nullable=True),
        sa.Column("owner_replica_num", sa.Integer(), nullable=True),
        sa.Column("owner_child_id", sa.String(length=255), nullable=True),
        sa.Column("machine_id", sa.String(length=255), nullable=True),
        sa.Column("origin_ip", sa.String(length=64), nullable=True),
        sa.Column("private_http_target", sa.String(length=512), nullable=True),
        sa.Column("auth_policy", sa.String(length=32), nullable=False),
        sa.Column("readiness_path", sa.String(length=255), nullable=False),
        sa.Column("last_error", sa.Text(), nullable=True),
        sa.Column("quarantine_until", sa.DateTime(), nullable=True),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("assigned_at", sa.DateTime(), nullable=True),
        sa.Column("released_at", sa.DateTime(), nullable=True),
        sa.Column("updated_at", sa.DateTime(), nullable=False),
        sa.ForeignKeyConstraint(["machine_id"], ["direct_origin_machines.machine_id"], ondelete="SET NULL"),
        sa.ForeignKeyConstraint(["project_id"], ["projects.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("hostname"),
    )
    op.create_index("ix_direct_endpoints_project_state", "direct_endpoints", ["project_id", "state"])
    op.create_index("ix_direct_endpoints_owner_run", "direct_endpoints", ["owner_run_id"])
    op.create_index("ix_direct_endpoints_machine", "direct_endpoints", ["machine_id"])

    op.create_table(
        "direct_endpoint_dns",
        sa.Column("endpoint_id", sa.Uuid(), nullable=False),
        sa.Column("cloudflare_zone_id", sa.String(length=64), nullable=False),
        sa.Column("cloudflare_record_id", sa.String(length=64), nullable=True),
        sa.Column("record_type", sa.String(length=8), nullable=False),
        sa.Column("desired_origin_ip", sa.String(length=64), nullable=True),
        sa.Column("observed_origin_ip", sa.String(length=64), nullable=True),
        sa.Column("desired_generation", sa.Integer(), nullable=False),
        sa.Column("sync_status", sa.String(length=32), nullable=False),
        sa.Column("last_synced_at", sa.DateTime(), nullable=True),
        sa.Column("last_error", sa.Text(), nullable=True),
        sa.ForeignKeyConstraint(["endpoint_id"], ["direct_endpoints.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("endpoint_id"),
    )

    op.create_table(
        "direct_endpoint_host_routes",
        sa.Column("endpoint_id", sa.Uuid(), nullable=False),
        sa.Column("machine_id", sa.String(length=255), nullable=False),
        sa.Column("hostname", sa.String(length=255), nullable=False),
        sa.Column("private_target", sa.String(length=512), nullable=False),
        sa.Column("generation", sa.Integer(), nullable=False),
        sa.Column("route_revision", sa.Integer(), nullable=False),
        sa.Column("desired_state", sa.String(length=32), nullable=False),
        sa.Column("observed_state", sa.String(length=32), nullable=True),
        sa.Column("agent_boot_id", sa.String(length=64), nullable=True),
        sa.Column("acknowledged_at", sa.DateTime(), nullable=True),
        sa.ForeignKeyConstraint(["endpoint_id"], ["direct_endpoints.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("endpoint_id"),
    )

    op.create_table(
        "direct_endpoint_health_current",
        sa.Column("endpoint_id", sa.Uuid(), nullable=False),
        sa.Column("check_type", sa.String(length=64), nullable=False),
        sa.Column("status", sa.String(length=32), nullable=False),
        sa.Column("consecutive_failures", sa.Integer(), nullable=False),
        sa.Column("last_http_status", sa.Integer(), nullable=True),
        sa.Column("last_latency_ms", sa.Integer(), nullable=True),
        sa.Column("last_checked_at", sa.DateTime(), nullable=True),
        sa.Column("last_healthy_at", sa.DateTime(), nullable=True),
        sa.ForeignKeyConstraint(["endpoint_id"], ["direct_endpoints.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("endpoint_id", "check_type"),
    )

    op.create_table(
        "direct_endpoint_health_history",
        sa.Column("id", sa.BigInteger(), autoincrement=True, nullable=False),
        sa.Column("endpoint_id", sa.Uuid(), nullable=False),
        sa.Column("generation", sa.Integer(), nullable=False),
        sa.Column("checked_at", sa.DateTime(), nullable=False),
        sa.Column("check_type", sa.String(length=64), nullable=False),
        sa.Column("status", sa.String(length=32), nullable=False),
        sa.Column("http_status", sa.Integer(), nullable=True),
        sa.Column("latency_ms", sa.Integer(), nullable=True),
        sa.Column("error_code", sa.String(length=64), nullable=True),
        sa.Column("error_message", sa.Text(), nullable=True),
        sa.ForeignKeyConstraint(["endpoint_id"], ["direct_endpoints.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(
        "ix_direct_endpoint_health_history_ep_time",
        "direct_endpoint_health_history",
        ["endpoint_id", "checked_at"],
    )

    op.create_table(
        "direct_endpoint_operations",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("endpoint_id", sa.Uuid(), nullable=True),
        sa.Column("project_id", sa.Uuid(), nullable=False),
        sa.Column("stage", sa.String(length=64), nullable=False),
        sa.Column("payload_json", sa.Text(), nullable=False),
        sa.Column("last_error", sa.Text(), nullable=True),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("updated_at", sa.DateTime(), nullable=False),
        sa.ForeignKeyConstraint(["endpoint_id"], ["direct_endpoints.id"], ondelete="SET NULL"),
        sa.ForeignKeyConstraint(["project_id"], ["projects.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
    )

    op.create_table(
        "direct_endpoint_idempotency",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("project_id", sa.Uuid(), nullable=False),
        sa.Column("idempotency_key", sa.String(length=255), nullable=False),
        sa.Column("request_hash", sa.String(length=128), nullable=False),
        sa.Column("response_json", sa.Text(), nullable=False),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("expires_at", sa.DateTime(), nullable=False),
        sa.ForeignKeyConstraint(["project_id"], ["projects.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("project_id", "idempotency_key", name="uq_direct_endpoint_idempotency"),
    )

    op.create_table(
        "direct_endpoint_audit_events",
        sa.Column("id", sa.BigInteger(), autoincrement=True, nullable=False),
        sa.Column("endpoint_id", sa.Uuid(), nullable=True),
        sa.Column("project_id", sa.Uuid(), nullable=False),
        sa.Column("event_type", sa.String(length=64), nullable=False),
        sa.Column("message", sa.Text(), nullable=False),
        sa.Column("details_json", sa.Text(), nullable=False),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.ForeignKeyConstraint(["project_id"], ["projects.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(
        "ix_direct_endpoint_audit_project_time",
        "direct_endpoint_audit_events",
        ["project_id", "created_at"],
    )

    op.create_table(
        "direct_endpoint_binding_history",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("endpoint_id", sa.Uuid(), nullable=False),
        sa.Column("generation", sa.Integer(), nullable=False),
        sa.Column("route_revision", sa.Integer(), nullable=False),
        sa.Column("machine_id", sa.String(length=255), nullable=True),
        sa.Column("private_http_target", sa.String(length=512), nullable=True),
        sa.Column("owner_run_id", sa.Uuid(), nullable=True),
        sa.Column("owner_job_id", sa.Uuid(), nullable=True),
        sa.Column("bound_at", sa.DateTime(), nullable=False),
        sa.Column("released_at", sa.DateTime(), nullable=True),
        sa.Column("release_reason", sa.String(length=255), nullable=True),
        sa.ForeignKeyConstraint(["endpoint_id"], ["direct_endpoints.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
    )


def downgrade() -> None:
    op.drop_table("direct_endpoint_binding_history")
    op.drop_index("ix_direct_endpoint_audit_project_time", table_name="direct_endpoint_audit_events")
    op.drop_table("direct_endpoint_audit_events")
    op.drop_table("direct_endpoint_idempotency")
    op.drop_table("direct_endpoint_operations")
    op.drop_index(
        "ix_direct_endpoint_health_history_ep_time", table_name="direct_endpoint_health_history"
    )
    op.drop_table("direct_endpoint_health_history")
    op.drop_table("direct_endpoint_health_current")
    op.drop_table("direct_endpoint_host_routes")
    op.drop_table("direct_endpoint_dns")
    op.drop_index("ix_direct_endpoints_machine", table_name="direct_endpoints")
    op.drop_index("ix_direct_endpoints_owner_run", table_name="direct_endpoints")
    op.drop_index("ix_direct_endpoints_project_state", table_name="direct_endpoints")
    op.drop_table("direct_endpoints")
    op.drop_table("direct_origin_machines")
