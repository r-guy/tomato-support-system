from datetime import datetime, timezone
from decimal import Decimal

from sqlalchemy import (
    Boolean,
    Column,
    DateTime,
    Float,
    ForeignKey,
    Index,
    Integer,
    JSON,
    Numeric,
    String,
    Text,
    UniqueConstraint,
)
from sqlalchemy.orm import relationship
from pgvector.sqlalchemy import Vector

from .database import Base


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


class Team(Base):
    __tablename__ = "teams"
    __table_args__ = (
        UniqueConstraint("name", name="uq_teams_name"),
    )

    id = Column(Integer, primary_key=True)
    name = Column(String(120), nullable=False)
    budget_limit = Column(Numeric(18, 2), nullable=False, default=Decimal("1000.00"))
    current_spend = Column(Numeric(18, 8), nullable=False, default=Decimal("0"))
    reserved_spend = Column(
        Numeric(18, 8),
        nullable=False,
        default=Decimal("0"),
        server_default="0",
    )
    created_at = Column(DateTime(timezone=True), nullable=False, default=utc_now)

    api_keys = relationship("ApiKey", back_populates="team", cascade="all, delete-orphan")
    policies = relationship("Policy", back_populates="team", cascade="all, delete-orphan")


class ApiKey(Base):
    __tablename__ = "api_keys"
    __table_args__ = (
        UniqueConstraint("key_hash", name="uq_api_keys_key_hash"),
    )

    id = Column(Integer, primary_key=True)
    team_id = Column(Integer, ForeignKey("teams.id", ondelete="CASCADE"), nullable=False, index=True)
    key_hash = Column(String(64), nullable=False)
    key_prefix = Column(String(16), nullable=False)
    name = Column(String(120), nullable=False)
    is_active = Column(Boolean, nullable=False, default=True)
    # NULL means inherit the team's rate_limit_per_minute policy.
    rate_limit_per_minute = Column(Integer, nullable=True)
    created_at = Column(DateTime(timezone=True), nullable=False, default=utc_now)
    revoked_at = Column(DateTime(timezone=True), nullable=True)

    team = relationship("Team", back_populates="api_keys")


class Policy(Base):
    __tablename__ = "policies"
    __table_args__ = (
        UniqueConstraint("team_id", "policy_type", name="uq_policies_team_type"),
    )

    id = Column(Integer, primary_key=True)
    team_id = Column(Integer, ForeignKey("teams.id", ondelete="CASCADE"), nullable=False, index=True)
    policy_type = Column(String(80), nullable=False)
    policy_value = Column(Float, nullable=False)
    created_at = Column(DateTime(timezone=True), nullable=False, default=utc_now)

    team = relationship("Team", back_populates="policies")


class RateLimitBucket(Base):
    """Atomic fixed-minute counters, shared across gateway worker processes."""

    __tablename__ = "api_key_rate_limit_buckets"
    __table_args__ = (
        Index("ix_rate_limit_window_start", "window_start"),
    )

    api_key_id = Column(
        Integer,
        ForeignKey("api_keys.id", ondelete="CASCADE"),
        primary_key=True,
    )
    window_start = Column(DateTime(timezone=False), primary_key=True)
    request_count = Column(Integer, nullable=False)


class ModelPricing(Base):
    __tablename__ = "model_pricing"
    __table_args__ = (
        UniqueConstraint("provider_name", "model_name", name="uq_model_pricing_provider_model"),
    )

    id = Column(Integer, primary_key=True)
    provider_name = Column(String(80), nullable=False)
    model_name = Column(String(200), nullable=False)
    input_inr_per_million = Column(Numeric(18, 8), nullable=False)
    output_inr_per_million = Column(Numeric(18, 8), nullable=False)
    updated_at = Column(DateTime(timezone=True), nullable=False, default=utc_now)


class BudgetReservation(Base):
    __tablename__ = "budget_reservations"

    request_id = Column(String(36), primary_key=True)
    team_id = Column(Integer, ForeignKey("teams.id", ondelete="CASCADE"), nullable=False, index=True)
    api_key_id = Column(Integer, ForeignKey("api_keys.id", ondelete="CASCADE"), nullable=False, index=True)
    model_name = Column(String(200), nullable=False)
    reserved_input_inr = Column(Numeric(18, 8), nullable=False)
    reserved_output_inr = Column(Numeric(18, 8), nullable=False)
    reserved_amount_inr = Column(Numeric(18, 8), nullable=False)
    estimated_input_tokens = Column(Integer, nullable=False)
    reserved_completion_tokens = Column(Integer, nullable=False)
    status = Column(String(16), nullable=False, default="reserved", index=True)
    created_at = Column(DateTime(timezone=True), nullable=False, default=utc_now)
    settled_at = Column(DateTime(timezone=True), nullable=True)


class UsageRecord(Base):
    __tablename__ = "usage_records"

    request_id = Column(
        String(36),
        ForeignKey("budget_reservations.request_id", ondelete="RESTRICT"),
        primary_key=True,
    )
    team_id = Column(Integer, ForeignKey("teams.id", ondelete="CASCADE"), nullable=False, index=True)
    api_key_id = Column(Integer, ForeignKey("api_keys.id", ondelete="CASCADE"), nullable=False, index=True)
    provider_name = Column(String(80), nullable=False)
    model_name = Column(String(200), nullable=False)
    prompt_tokens = Column(Integer, nullable=False)
    completion_tokens = Column(Integer, nullable=False)
    total_tokens = Column(Integer, nullable=False)
    input_cost_inr = Column(Numeric(18, 8), nullable=False)
    output_cost_inr = Column(Numeric(18, 8), nullable=False)
    total_cost_inr = Column(Numeric(18, 8), nullable=False)
    usage_source = Column(String(24), nullable=False)
    created_at = Column(DateTime(timezone=True), nullable=False, default=utc_now)


class TraceRecord(Base):
    __tablename__ = "trace_records"

    event_id = Column(String(36), primary_key=True)
    trace_id = Column(String(36), nullable=False, index=True)
    event_type = Column(String(80), nullable=False)
    http_method = Column(String(12), nullable=False)
    route = Column(String(240), nullable=False)
    status_code = Column(Integer, nullable=False)
    started_at = Column(DateTime(timezone=True), nullable=False)
    finished_at = Column(DateTime(timezone=True), nullable=False)
    duration_ms = Column(Float, nullable=False)
    team_id = Column(Integer, nullable=True, index=True)
    api_key_id = Column(Integer, nullable=True, index=True)
    provider_name = Column(String(80), nullable=True)
    model_name = Column(String(200), nullable=True)
    stream = Column(Boolean, nullable=False, default=False)
    prompt_tokens = Column(Integer, nullable=True)
    completion_tokens = Column(Integer, nullable=True)
    total_tokens = Column(Integer, nullable=True)
    cost_inr = Column(Numeric(18, 8), nullable=True)
    usage_source = Column(String(24), nullable=True)
    error_type = Column(String(120), nullable=True)
    cache_hit = Column(Boolean, nullable=False, default=False, server_default="false")
    cache_layer = Column(String(24), nullable=True)
    cache_similarity = Column(Float, nullable=True)


class SemanticCacheEntry(Base):
    __tablename__ = "semantic_cache_entries"
    __table_args__ = (
        UniqueConstraint(
            "team_id",
            "model_name",
            "input_fingerprint",
            name="uq_semantic_cache_team_model_fingerprint",
        ),
        Index("ix_semantic_cache_team_model", "team_id", "model_name"),
        Index("ix_semantic_cache_expires_at", "expires_at"),
        Index(
            "semantic_cache_prompt_ann",
            "prompt_embedding",
            postgresql_using="lakebase_ann",
            postgresql_ops={"prompt_embedding": "vector_cosine_ops"},
        ),
    )

    id = Column(Integer, primary_key=True)
    team_id = Column(Integer, ForeignKey("teams.id", ondelete="CASCADE"), nullable=False)
    model_name = Column(String(200), nullable=False)
    embedding_model = Column(String(120), nullable=False)
    input_fingerprint = Column(String(64), nullable=False)
    cache_signature = Column(String(64), nullable=False)
    prompt_embedding = Column(Vector(1024), nullable=True)
    response_embedding = Column(Vector(1024), nullable=True)
    response_json = Column(JSON, nullable=False)
    created_at = Column(DateTime(timezone=True), nullable=False, default=utc_now)
    expires_at = Column(DateTime(timezone=True), nullable=False)


class TeamGuardrailSettings(Base):
    __tablename__ = "team_guardrail_settings"

    team_id = Column(
        Integer,
        ForeignKey("teams.id", ondelete="CASCADE"),
        primary_key=True,
    )
    pii_redaction_enabled = Column(Boolean, nullable=False, default=True, server_default="true")
    blocked_topics = Column(JSON, nullable=False, default=list)
    updated_at = Column(DateTime(timezone=True), nullable=False, default=utc_now)


class TeamShadowPolicy(Base):
    __tablename__ = "team_shadow_policies"

    team_id = Column(
        Integer,
        ForeignKey("teams.id", ondelete="CASCADE"),
        primary_key=True,
    )
    enabled = Column(Boolean, nullable=False, default=False, server_default="false")
    candidate_model = Column(String(200), nullable=False)
    sample_rate = Column(Float, nullable=False, default=1.0, server_default="1")
    updated_at = Column(DateTime(timezone=True), nullable=False, default=utc_now)


class TeamRoutingPolicy(Base):
    __tablename__ = "team_routing_policies"

    team_id = Column(
        Integer,
        ForeignKey("teams.id", ondelete="CASCADE"),
        primary_key=True,
    )
    auto_model = Column(String(200), nullable=False)
    updated_at = Column(DateTime(timezone=True), nullable=False, default=utc_now)


class ShadowResult(Base):
    __tablename__ = "shadow_results"

    id = Column(Integer, primary_key=True)
    trace_id = Column(String(36), nullable=False, index=True)
    team_id = Column(Integer, ForeignKey("teams.id", ondelete="CASCADE"), nullable=False, index=True)
    api_key_id = Column(Integer, ForeignKey("api_keys.id", ondelete="SET NULL"), nullable=True)
    source_model = Column(String(200), nullable=False)
    candidate_model = Column(String(200), nullable=False)
    provider_name = Column(String(80), nullable=True)
    status = Column(String(24), nullable=False, index=True)
    primary_output = Column(Text, nullable=True)
    candidate_output = Column(Text, nullable=True)
    exact_match = Column(Boolean, nullable=True)
    duration_ms = Column(Float, nullable=True)
    prompt_tokens = Column(Integer, nullable=False, default=0)
    completion_tokens = Column(Integer, nullable=False, default=0)
    cost_inr = Column(Numeric(18, 8), nullable=False, default=Decimal("0"))
    error_type = Column(String(80), nullable=True)
    created_at = Column(DateTime(timezone=True), nullable=False, default=utc_now)


class RegisteredPrompt(Base):
    __tablename__ = "registered_prompts"
    __table_args__ = (
        UniqueConstraint("team_id", "name", name="uq_registered_prompts_team_name"),
    )

    id = Column(Integer, primary_key=True)
    team_id = Column(Integer, ForeignKey("teams.id", ondelete="CASCADE"), nullable=False, index=True)
    name = Column(String(120), nullable=False)
    description = Column(String(500), nullable=False, default="")
    active_version = Column(Integer, nullable=True)
    created_at = Column(DateTime(timezone=True), nullable=False, default=utc_now)
    updated_at = Column(DateTime(timezone=True), nullable=False, default=utc_now)


class PromptVersion(Base):
    __tablename__ = "prompt_versions"
    __table_args__ = (
        UniqueConstraint("prompt_id", "version", name="uq_prompt_versions_prompt_version"),
    )

    id = Column(Integer, primary_key=True)
    prompt_id = Column(
        Integer,
        ForeignKey("registered_prompts.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    version = Column(Integer, nullable=False)
    messages_template = Column(JSON, nullable=False)
    input_variables = Column(JSON, nullable=False, default=list)
    change_note = Column(String(500), nullable=False, default="")
    created_by_api_key_id = Column(Integer, ForeignKey("api_keys.id", ondelete="SET NULL"), nullable=True)
    created_at = Column(DateTime(timezone=True), nullable=False, default=utc_now)


class EvaluationDataset(Base):
    __tablename__ = "evaluation_datasets"
    __table_args__ = (
        UniqueConstraint("team_id", "name", name="uq_evaluation_datasets_team_name"),
    )

    id = Column(Integer, primary_key=True)
    team_id = Column(Integer, ForeignKey("teams.id", ondelete="CASCADE"), nullable=False, index=True)
    name = Column(String(120), nullable=False)
    description = Column(String(500), nullable=False, default="")
    created_by_api_key_id = Column(Integer, ForeignKey("api_keys.id", ondelete="SET NULL"), nullable=True)
    created_at = Column(DateTime(timezone=True), nullable=False, default=utc_now)


class EvaluationCase(Base):
    __tablename__ = "evaluation_cases"
    __table_args__ = (
        UniqueConstraint("dataset_id", "case_key", name="uq_evaluation_cases_dataset_key"),
    )

    id = Column(Integer, primary_key=True)
    dataset_id = Column(
        Integer,
        ForeignKey("evaluation_datasets.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    case_key = Column(String(120), nullable=False)
    inputs = Column(JSON, nullable=False)
    expected_output = Column(JSON, nullable=True)
    created_at = Column(DateTime(timezone=True), nullable=False, default=utc_now)


class EvaluationRun(Base):
    __tablename__ = "evaluation_runs"

    id = Column(String(36), primary_key=True)
    team_id = Column(Integer, ForeignKey("teams.id", ondelete="CASCADE"), nullable=False, index=True)
    dataset_id = Column(Integer, ForeignKey("evaluation_datasets.id", ondelete="RESTRICT"), nullable=False)
    prompt_a_version_id = Column(
        Integer,
        ForeignKey("prompt_versions.id", ondelete="RESTRICT"),
        nullable=False,
    )
    prompt_b_version_id = Column(
        Integer,
        ForeignKey("prompt_versions.id", ondelete="RESTRICT"),
        nullable=False,
    )
    model_names = Column(JSON, nullable=False)
    status = Column(String(16), nullable=False, default="running", index=True)
    summary = Column(JSON, nullable=True)
    created_by_api_key_id = Column(Integer, ForeignKey("api_keys.id", ondelete="SET NULL"), nullable=True)
    created_at = Column(DateTime(timezone=True), nullable=False, default=utc_now)
    completed_at = Column(DateTime(timezone=True), nullable=True)


class EvaluationResult(Base):
    __tablename__ = "evaluation_results"
    __table_args__ = (
        UniqueConstraint(
            "run_id",
            "case_id",
            "prompt_version_id",
            "model_name",
            name="uq_evaluation_results_run_case_version_model",
        ),
    )

    id = Column(Integer, primary_key=True)
    run_id = Column(
        String(36),
        ForeignKey("evaluation_runs.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    case_id = Column(
        Integer,
        ForeignKey("evaluation_cases.id", ondelete="RESTRICT"),
        nullable=False,
    )
    prompt_version_id = Column(
        Integer,
        ForeignKey("prompt_versions.id", ondelete="RESTRICT"),
        nullable=False,
    )
    variant = Column(String(1), nullable=False)
    model_name = Column(String(200), nullable=False)
    provider_name = Column(String(80), nullable=True)
    output_text = Column(Text, nullable=True)
    exact_match = Column(Boolean, nullable=True)
    duration_ms = Column(Float, nullable=True)
    prompt_tokens = Column(Integer, nullable=False, default=0)
    completion_tokens = Column(Integer, nullable=False, default=0)
    cost_inr = Column(Numeric(18, 8), nullable=False, default=Decimal("0"))
    error_type = Column(String(80), nullable=True)
    created_at = Column(DateTime(timezone=True), nullable=False, default=utc_now)
