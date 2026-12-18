"""Add RunModel.termination_reason_message and RunModel.job_submission_failures

Revision ID: 3d5604f904d4
Revises: e4a1c9f2b7d3
Create Date: 2026-12-09 12:00:00.000000+00:00

"""

import sqlalchemy as sa
from alembic import op

import dstack._internal.server.models

# revision identifiers, used by Alembic.
revision = "3d5604f904d4"
down_revision = "e4a1c9f2b7d3"
branch_labels = None
depends_on = None


def upgrade() -> None:
    with op.batch_alter_table("runs", schema=None) as batch_op:
        batch_op.add_column(sa.Column("termination_reason_message", sa.Text(), nullable=True))
        batch_op.add_column(
            sa.Column("job_submission_failures", sa.Integer(), server_default="0", nullable=False)
        )
        batch_op.add_column(
            sa.Column(
                "job_submission_failed_at",
                dstack._internal.server.models.NaiveDateTime(),
                nullable=True,
            )
        )


def downgrade() -> None:
    with op.batch_alter_table("runs", schema=None) as batch_op:
        batch_op.drop_column("job_submission_failed_at")
        batch_op.drop_column("job_submission_failures")
        batch_op.drop_column("termination_reason_message")
