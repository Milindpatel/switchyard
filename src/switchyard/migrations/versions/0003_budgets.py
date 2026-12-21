"""Team budgets in US dollars, and a row per completed call for spend reports (milestone 5).

Revision ID: 0003
"""

import sqlalchemy as sa
from alembic import op

from switchyard.db import UTCDateTime

revision = "0003"
down_revision = "0002"


def upgrade() -> None:
    op.add_column("teams", sa.Column("daily_budget_usd", sa.Numeric(12, 2), nullable=True))
    op.add_column("teams", sa.Column("monthly_budget_usd", sa.Numeric(12, 2), nullable=True))
    op.add_column("teams", sa.Column("budget_alert_percent", sa.Integer, nullable=True))
    op.create_table(
        "usage_events",
        sa.Column("id", sa.Integer, primary_key=True),
        sa.Column("at", UTCDateTime(), nullable=False, index=True),
        sa.Column("team_id", sa.Integer, sa.ForeignKey("teams.id"), nullable=False, index=True),
        sa.Column("key_id", sa.Integer, sa.ForeignKey("api_keys.id"), nullable=False),
        sa.Column("model", sa.String(128), nullable=False),
        sa.Column("provider", sa.String(32), nullable=False),
        sa.Column("prompt_tokens", sa.Integer, nullable=False),
        sa.Column("completion_tokens", sa.Integer, nullable=False),
        sa.Column("cache_read_tokens", sa.Integer, nullable=False),
        sa.Column("cache_write_tokens", sa.Integer, nullable=False),
        sa.Column("cost_usd", sa.Numeric(14, 8), nullable=True),
    )


def downgrade() -> None:
    op.drop_table("usage_events")
    with op.batch_alter_table("teams") as batch:
        batch.drop_column("budget_alert_percent")
        batch.drop_column("monthly_budget_usd")
        batch.drop_column("daily_budget_usd")
