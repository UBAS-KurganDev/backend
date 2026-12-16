"""Transient airport-pair jobs shared by workers and scraper nodes."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision = "0004"
down_revision = "0003"


def upgrade() -> None:
    op.create_table(
        "scraper_jobs",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("request", JSONB(), nullable=False),
        sa.Column("result", JSONB()),
        sa.Column("error", sa.Text()),
        sa.Column("attempt", sa.Integer(), nullable=False),
        sa.Column("limit_attempts", sa.Integer(), nullable=False),
        sa.Column("token", sa.Uuid()),
        sa.Column("available_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
    )
    for name in ("available_at", "expires_at"):
        op.create_index(f"ix_scraper_jobs_{name}", "scraper_jobs", [name])


def downgrade() -> None:
    op.drop_table("scraper_jobs")
