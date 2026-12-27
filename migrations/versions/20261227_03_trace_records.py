"""Add structured trace storage.

Revision ID: 20261227_03
Revises: 20261227_02
"""
from alembic import op
import sqlalchemy as sa

revision = "20261227_03"
down_revision = "20261227_02"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "trace_records",
        sa.Column("event_id", sa.String(length=36), primary_key=True),
        sa.Column("trace_id", sa.String(length=36), nullable=False),
        sa.Column("event_type", sa.String(length=80), nullable=False),
        sa.Column("http_method", sa.String(length=12), nullable=False),
        sa.Column("route", sa.String(length=240), nullable=False),
        sa.Column("status_code", sa.Integer(), nullable=False),
        sa.Column("started_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("finished_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("duration_ms", sa.Float(), nullable=False),
        sa.Column("team_id", sa.Integer(), nullable=True),
        sa.Column("api_key_id", sa.Integer(), nullable=True),
        sa.Column("provider_name", sa.String(length=80), nullable=True),
        sa.Column("model_name", sa.String(length=200), nullable=True),
        sa.Column("stream", sa.Boolean(), nullable=False),
        sa.Column("prompt_tokens", sa.Integer(), nullable=True),
        sa.Column("completion_tokens", sa.Integer(), nullable=True),
        sa.Column("total_tokens", sa.Integer(), nullable=True),
        sa.Column("cost_inr", sa.Numeric(18, 8), nullable=True),
        sa.Column("usage_source", sa.String(length=24), nullable=True),
        sa.Column("error_type", sa.String(length=120), nullable=True),
    )
    op.create_index("ix_trace_records_trace_id", "trace_records", ["trace_id"])
    op.create_index("ix_trace_records_team_id", "trace_records", ["team_id"])
    op.create_index("ix_trace_records_api_key_id", "trace_records", ["api_key_id"])


def downgrade() -> None:
    op.drop_index("ix_trace_records_api_key_id", table_name="trace_records")
    op.drop_index("ix_trace_records_team_id", table_name="trace_records")
    op.drop_index("ix_trace_records_trace_id", table_name="trace_records")
    op.drop_table("trace_records")
