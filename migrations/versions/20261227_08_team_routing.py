"""Add per-team model:auto routing policy.

Revision ID: 20261227_08
Revises: 20261227_07
"""
from alembic import op
import sqlalchemy as sa

revision = "20261227_08"
down_revision = "20261227_07"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "team_routing_policies",
        sa.Column("team_id", sa.Integer(), nullable=False),
        sa.Column("auto_model", sa.String(length=200), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(["team_id"], ["teams.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("team_id"),
    )


def downgrade() -> None:
    op.drop_table("team_routing_policies")
