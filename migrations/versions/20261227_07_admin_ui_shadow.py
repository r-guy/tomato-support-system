"""Add team shadow policies and comparison results.

Revision ID: 20261227_07
Revises: 20261227_06
"""
from alembic import op
import sqlalchemy as sa

revision = "20261227_07"
down_revision = "20261227_06"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "team_shadow_policies",
        sa.Column("team_id", sa.Integer(), nullable=False),
        sa.Column("enabled", sa.Boolean(), server_default=sa.false(), nullable=False),
        sa.Column("candidate_model", sa.String(length=200), nullable=False),
        sa.Column("sample_rate", sa.Float(), server_default="1", nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(["team_id"], ["teams.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("team_id"),
    )
    op.create_table(
        "shadow_results",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("trace_id", sa.String(length=36), nullable=False),
        sa.Column("team_id", sa.Integer(), nullable=False),
        sa.Column("api_key_id", sa.Integer(), nullable=True),
        sa.Column("source_model", sa.String(length=200), nullable=False),
        sa.Column("candidate_model", sa.String(length=200), nullable=False),
        sa.Column("provider_name", sa.String(length=80), nullable=True),
        sa.Column("status", sa.String(length=24), nullable=False),
        sa.Column("primary_output", sa.Text(), nullable=True),
        sa.Column("candidate_output", sa.Text(), nullable=True),
        sa.Column("exact_match", sa.Boolean(), nullable=True),
        sa.Column("duration_ms", sa.Float(), nullable=True),
        sa.Column("prompt_tokens", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("completion_tokens", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("cost_inr", sa.Numeric(18, 8), nullable=False, server_default="0"),
        sa.Column("error_type", sa.String(length=80), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(["team_id"], ["teams.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["api_key_id"], ["api_keys.id"], ondelete="SET NULL"),
    )
    op.create_index("ix_shadow_results_trace_id", "shadow_results", ["trace_id"])
    op.create_index("ix_shadow_results_team_id", "shadow_results", ["team_id"])
    op.create_index("ix_shadow_results_status", "shadow_results", ["status"])


def downgrade() -> None:
    op.drop_index("ix_shadow_results_status", table_name="shadow_results")
    op.drop_index("ix_shadow_results_team_id", table_name="shadow_results")
    op.drop_index("ix_shadow_results_trace_id", table_name="shadow_results")
    op.drop_table("shadow_results")
    op.drop_table("team_shadow_policies")
