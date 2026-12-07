"""Persist daily root-post analytics without changing publishing records."""

import sqlalchemy as sa
from alembic import op

revision = "20261206_market_metrics"
down_revision = "20261119_email_schedule"
branch_labels = depends_on = None


def upgrade():
    op.create_table(
        "x_metric_snapshots",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("root_id", sa.String(36), sa.ForeignKey("x_posts.id"), nullable=False),
        sa.Column("observed_date", sa.Date(), nullable=False),
        sa.Column("metrics", sa.JSON(), nullable=False),
        sa.UniqueConstraint("root_id", "observed_date", name="uq_x_metrics_root_day"),
    )
    op.create_index("ix_x_metric_snapshots_root_id", "x_metric_snapshots", ["root_id"])


def downgrade():
    op.drop_table("x_metric_snapshots")
