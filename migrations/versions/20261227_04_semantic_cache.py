"""Add per-team semantic cache storage.

Revision ID: 20261227_04
Revises: 20261227_03
"""
from alembic import op
import sqlalchemy as sa
from pgvector.sqlalchemy import Vector

revision = "20261227_04"
down_revision = "20261227_03"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("CREATE EXTENSION IF NOT EXISTS lakebase_vector CASCADE")
    op.add_column(
        "trace_records",
        sa.Column("cache_hit", sa.Boolean(), nullable=False, server_default=sa.false()),
    )
    op.add_column("trace_records", sa.Column("cache_layer", sa.String(length=24), nullable=True))
    op.add_column("trace_records", sa.Column("cache_similarity", sa.Float(), nullable=True))
    op.create_table(
        "semantic_cache_entries",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("team_id", sa.Integer(), nullable=False),
        sa.Column("model_name", sa.String(length=200), nullable=False),
        sa.Column("embedding_model", sa.String(length=120), nullable=False),
        sa.Column("input_fingerprint", sa.String(length=64), nullable=False),
        sa.Column("cache_signature", sa.String(length=64), nullable=False),
        sa.Column("prompt_embedding", Vector(1024), nullable=True),
        sa.Column("response_embedding", Vector(1024), nullable=True),
        sa.Column("response_json", sa.JSON(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(["team_id"], ["teams.id"], ondelete="CASCADE"),
        sa.UniqueConstraint(
            "team_id",
            "model_name",
            "input_fingerprint",
            name="uq_semantic_cache_team_model_fingerprint",
        ),
    )
    op.create_index(
        "ix_semantic_cache_team_model",
        "semantic_cache_entries",
        ["team_id", "model_name"],
    )
    op.create_index(
        "ix_semantic_cache_expires_at",
        "semantic_cache_entries",
        ["expires_at"],
    )
    op.execute(
        "CREATE INDEX semantic_cache_prompt_ann "
        "ON semantic_cache_entries USING lakebase_ann "
        "(prompt_embedding vector_cosine_ops)"
    )


def downgrade() -> None:
    op.execute("DROP INDEX IF EXISTS semantic_cache_prompt_ann")
    op.drop_index("ix_semantic_cache_expires_at", table_name="semantic_cache_entries")
    op.drop_index("ix_semantic_cache_team_model", table_name="semantic_cache_entries")
    op.drop_table("semantic_cache_entries")
    op.drop_column("trace_records", "cache_similarity")
    op.drop_column("trace_records", "cache_layer")
    op.drop_column("trace_records", "cache_hit")
    # Keep lakebase_vector installed; other project tables may use it.
