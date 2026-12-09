"""Persist bounded planner progress for the query status endpoint."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision = "0003"
down_revision = "0002"


def upgrade() -> None:
    op.add_column("route_queries", sa.Column("progress_json", JSONB()))


def downgrade() -> None:
    op.drop_column("route_queries", "progress_json")
