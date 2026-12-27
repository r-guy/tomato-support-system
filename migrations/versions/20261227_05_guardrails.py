"""Add per-team guardrail settings.

Revision ID: 20261227_05
Revises: 20261227_04
"""
from alembic import op
import sqlalchemy as sa

revision = "20261227_05"
down_revision = "20261227_04"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "team_guardrail_settings",
        sa.Column("team_id", sa.Integer(), nullable=False),
        sa.Column(
            "pii_redaction_enabled",
            sa.Boolean(),
            nullable=False,
            server_default=sa.true(),
        ),
        sa.Column(
            "blocked_topics",
            sa.JSON(),
            nullable=False,
            server_default=sa.text("'[]'"),
        ),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(["team_id"], ["teams.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("team_id"),
    )


def downgrade() -> None:
    op.drop_table("team_guardrail_settings")
