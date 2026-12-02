"""Add JobModel.ssh_private_key and JobModel.ssh_public_key

Revision ID: 48a5ccb8042d
Revises: e4a1c9f2b7d3
Create Date: 2026-12-02 12:00:00.000000+00:00

"""

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision = "48a5ccb8042d"
down_revision = "e4a1c9f2b7d3"
branch_labels = None
depends_on = None


def upgrade() -> None:
    with op.batch_alter_table("jobs", schema=None) as batch_op:
        batch_op.add_column(sa.Column("ssh_private_key", sa.Text(), nullable=True))
        batch_op.add_column(sa.Column("ssh_public_key", sa.Text(), nullable=True))


def downgrade() -> None:
    with op.batch_alter_table("jobs", schema=None) as batch_op:
        batch_op.drop_column("ssh_public_key")
        batch_op.drop_column("ssh_private_key")
