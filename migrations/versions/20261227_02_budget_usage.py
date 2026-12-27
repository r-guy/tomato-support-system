"""Add team budgets, pricing, reservations, and usage ledger.

Revision ID: 20261227_02
Revises: 20261227_01
"""
from alembic import op
import sqlalchemy as sa

revision = "20261227_02"
down_revision = "20261227_01"
branch_labels = None
depends_on = None


def upgrade() -> None:
    with op.batch_alter_table("teams") as batch:
        batch.alter_column(
            "budget_limit",
            existing_type=sa.Float(),
            type_=sa.Numeric(18, 2),
            existing_nullable=False,
            postgresql_using="budget_limit::numeric(18,2)",
        )
        batch.alter_column(
            "current_spend",
            existing_type=sa.Float(),
            type_=sa.Numeric(18, 8),
            existing_nullable=False,
            postgresql_using="current_spend::numeric(18,8)",
        )
        batch.add_column(
            sa.Column(
                "reserved_spend",
                sa.Numeric(18, 8),
                nullable=False,
                server_default=sa.text("0"),
            )
        )

    op.create_table(
        "model_pricing",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("provider_name", sa.String(length=80), nullable=False),
        sa.Column("model_name", sa.String(length=200), nullable=False),
        sa.Column("input_inr_per_million", sa.Numeric(18, 8), nullable=False),
        sa.Column("output_inr_per_million", sa.Numeric(18, 8), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.UniqueConstraint(
            "provider_name",
            "model_name",
            name="uq_model_pricing_provider_model",
        ),
    )

    op.create_table(
        "budget_reservations",
        sa.Column("request_id", sa.String(length=36), primary_key=True),
        sa.Column("team_id", sa.Integer(), nullable=False),
        sa.Column("api_key_id", sa.Integer(), nullable=False),
        sa.Column("model_name", sa.String(length=200), nullable=False),
        sa.Column("reserved_input_inr", sa.Numeric(18, 8), nullable=False),
        sa.Column("reserved_output_inr", sa.Numeric(18, 8), nullable=False),
        sa.Column("reserved_amount_inr", sa.Numeric(18, 8), nullable=False),
        sa.Column("estimated_input_tokens", sa.Integer(), nullable=False),
        sa.Column("reserved_completion_tokens", sa.Integer(), nullable=False),
        sa.Column("status", sa.String(length=16), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("settled_at", sa.DateTime(timezone=True), nullable=True),
        sa.ForeignKeyConstraint(["team_id"], ["teams.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["api_key_id"], ["api_keys.id"], ondelete="CASCADE"),
    )
    op.create_index("ix_budget_reservations_team_id", "budget_reservations", ["team_id"])
    op.create_index("ix_budget_reservations_api_key_id", "budget_reservations", ["api_key_id"])
    op.create_index("ix_budget_reservations_status", "budget_reservations", ["status"])

    op.create_table(
        "usage_records",
        sa.Column("request_id", sa.String(length=36), primary_key=True),
        sa.Column("team_id", sa.Integer(), nullable=False),
        sa.Column("api_key_id", sa.Integer(), nullable=False),
        sa.Column("provider_name", sa.String(length=80), nullable=False),
        sa.Column("model_name", sa.String(length=200), nullable=False),
        sa.Column("prompt_tokens", sa.Integer(), nullable=False),
        sa.Column("completion_tokens", sa.Integer(), nullable=False),
        sa.Column("total_tokens", sa.Integer(), nullable=False),
        sa.Column("input_cost_inr", sa.Numeric(18, 8), nullable=False),
        sa.Column("output_cost_inr", sa.Numeric(18, 8), nullable=False),
        sa.Column("total_cost_inr", sa.Numeric(18, 8), nullable=False),
        sa.Column("usage_source", sa.String(length=24), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(["request_id"], ["budget_reservations.request_id"], ondelete="RESTRICT"),
        sa.ForeignKeyConstraint(["team_id"], ["teams.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["api_key_id"], ["api_keys.id"], ondelete="CASCADE"),
    )
    op.create_index("ix_usage_records_team_id", "usage_records", ["team_id"])
    op.create_index("ix_usage_records_api_key_id", "usage_records", ["api_key_id"])


def downgrade() -> None:
    op.drop_index("ix_usage_records_api_key_id", table_name="usage_records")
    op.drop_index("ix_usage_records_team_id", table_name="usage_records")
    op.drop_table("usage_records")
    op.drop_index("ix_budget_reservations_status", table_name="budget_reservations")
    op.drop_index("ix_budget_reservations_api_key_id", table_name="budget_reservations")
    op.drop_index("ix_budget_reservations_team_id", table_name="budget_reservations")
    op.drop_table("budget_reservations")
    op.drop_table("model_pricing")

    with op.batch_alter_table("teams") as batch:
        batch.drop_column("reserved_spend")
        batch.alter_column(
            "current_spend",
            existing_type=sa.Numeric(18, 8),
            type_=sa.Float(),
            existing_nullable=False,
        )
        batch.alter_column(
            "budget_limit",
            existing_type=sa.Numeric(18, 2),
            type_=sa.Float(),
            existing_nullable=False,
        )
