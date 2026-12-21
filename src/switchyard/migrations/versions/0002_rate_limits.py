"""Requests and tokens per minute on teams and keys (milestone 4). Null means no limit.

Revision ID: 0002
"""

import sqlalchemy as sa
from alembic import op

revision = "0002"
down_revision = "0001"


def upgrade() -> None:
    for table in ("teams", "api_keys"):
        op.add_column(table, sa.Column("rpm", sa.Integer, nullable=True))
        op.add_column(table, sa.Column("tpm", sa.Integer, nullable=True))


def downgrade() -> None:
    for table in ("teams", "api_keys"):
        with op.batch_alter_table(table) as batch:
            batch.drop_column("tpm")
            batch.drop_column("rpm")
