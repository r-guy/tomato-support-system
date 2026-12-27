import hashlib
import secrets
from datetime import datetime, timezone
from decimal import Decimal

from sqlalchemy.orm import Session

from ..core.models_db import (
    ApiKey,
    ModelPricing,
    Policy,
    Team,
    TeamGuardrailSettings,
    TeamRoutingPolicy,
)

RATE_LIMIT_POLICY = "rate_limit_per_minute"
SEMANTIC_CACHE_ENABLED = "semantic_cache_enabled"
SEMANTIC_CACHE_THRESHOLD = "semantic_similarity_threshold"
SEMANTIC_CACHE_TTL = "semantic_cache_ttl_seconds"


class ControlPlaneRepository:
    def __init__(self, db: Session):
        self.db = db

    def create_team(
        self,
        name: str,
        budget_limit: float = 1000.0,
        rate_limit_per_minute: int | None = None,
    ) -> Team:
        if not name.strip():
            raise ValueError("Team name cannot be empty.")
        if budget_limit < 0:
            raise ValueError("Budget limit cannot be negative.")
        team = Team(name=name.strip(), budget_limit=Decimal(str(budget_limit)))
        self.db.add(team)
        self.db.flush()
        if rate_limit_per_minute is not None:
            self.set_team_rate_limit(team.id, rate_limit_per_minute)
        self.db.commit()
        self.db.refresh(team)
        return team

    def set_team_budget(self, team_id: int, budget_limit: Decimal | float) -> Team:
        amount = Decimal(str(budget_limit))
        if amount < 0:
            raise ValueError("Budget limit cannot be negative.")
        team = self.db.query(Team).filter(Team.id == team_id).one_or_none()
        if team is None:
            raise ValueError(f"Team {team_id} does not exist.")
        team.budget_limit = amount
        self.db.commit()
        self.db.refresh(team)
        return team

    def set_model_pricing(
        self,
        provider_name: str,
        model_name: str,
        input_inr_per_million: Decimal | float,
        output_inr_per_million: Decimal | float,
    ) -> ModelPricing:
        input_rate = Decimal(str(input_inr_per_million))
        output_rate = Decimal(str(output_inr_per_million))
        if input_rate < 0 or output_rate < 0:
            raise ValueError("Token prices cannot be negative.")
        provider_name = provider_name.strip()
        model_name = model_name.strip()
        if not provider_name or not model_name:
            raise ValueError("Provider and model names cannot be empty.")
        pricing = (
            self.db.query(ModelPricing)
            .filter(
                ModelPricing.provider_name == provider_name,
                ModelPricing.model_name == model_name,
            )
            .one_or_none()
        )
        if pricing is None:
            pricing = ModelPricing(
                provider_name=provider_name,
                model_name=model_name,
                input_inr_per_million=input_rate,
                output_inr_per_million=output_rate,
            )
            self.db.add(pricing)
        else:
            pricing.input_inr_per_million = input_rate
            pricing.output_inr_per_million = output_rate
            pricing.updated_at = datetime.now(timezone.utc)
        self.db.commit()
        self.db.refresh(pricing)
        return pricing

    def set_team_rate_limit(self, team_id: int, limit: int) -> Policy:
        if limit < 1:
            raise ValueError("Rate limit must be at least one request per minute.")
        policy = (
            self.db.query(Policy)
            .filter(Policy.team_id == team_id, Policy.policy_type == RATE_LIMIT_POLICY)
            .one_or_none()
        )
        if policy is None:
            policy = Policy(team_id=team_id, policy_type=RATE_LIMIT_POLICY, policy_value=limit)
            self.db.add(policy)
        else:
            policy.policy_value = limit
        self.db.commit()
        self.db.refresh(policy)
        return policy

    def create_api_key(
        self,
        team_id: int,
        name: str,
        rate_limit_per_minute: int | None = None,
    ) -> tuple[ApiKey, str]:
        if not name.strip():
            raise ValueError("API key name cannot be empty.")
        if rate_limit_per_minute is not None and rate_limit_per_minute < 1:
            raise ValueError("Rate limit must be at least one request per minute.")
        if self.db.query(Team.id).filter(Team.id == team_id).first() is None:
            raise ValueError(f"Team {team_id} does not exist.")

        raw_key = f"tk_{secrets.token_urlsafe(32)}"
        api_key = ApiKey(
            team_id=team_id,
            key_hash=hashlib.sha256(raw_key.encode("utf-8")).hexdigest(),
            key_prefix=raw_key[:12],
            name=name.strip(),
            rate_limit_per_minute=rate_limit_per_minute,
        )
        self.db.add(api_key)
        self.db.commit()
        self.db.refresh(api_key)
        # The raw key is returned only at creation and is never persisted.
        return api_key, raw_key

    def get_active_api_key(self, raw_key: str) -> ApiKey | None:
        digest = hashlib.sha256(raw_key.encode("utf-8")).hexdigest()
        return (
            self.db.query(ApiKey)
            .filter(ApiKey.key_hash == digest, ApiKey.is_active.is_(True))
            .one_or_none()
        )

    def get_team_rate_limit(self, team_id: int) -> int | None:
        value = (
            self.db.query(Policy.policy_value)
            .filter(
                Policy.team_id == team_id,
                Policy.policy_type == RATE_LIMIT_POLICY,
            )
            .scalar()
        )
        return int(value) if value is not None else None

    def get_semantic_cache_policy(self, team_id: int) -> tuple[bool, float, int]:
        values = {
            policy.policy_type: policy.policy_value
            for policy in self.db.query(Policy)
            .filter(
                Policy.team_id == team_id,
                Policy.policy_type.in_(
                    (SEMANTIC_CACHE_ENABLED, SEMANTIC_CACHE_THRESHOLD, SEMANTIC_CACHE_TTL)
                ),
            )
            .all()
        }
        return (
            bool(values.get(SEMANTIC_CACHE_ENABLED, 0)),
            float(values.get(SEMANTIC_CACHE_THRESHOLD, 0.92)),
            int(values.get(SEMANTIC_CACHE_TTL, 3600)),
        )

    def set_semantic_cache_policy(
        self,
        team_id: int,
        enabled: bool,
        similarity_threshold: float = 0.92,
        ttl_seconds: int = 3600,
    ) -> None:
        if not 0 <= similarity_threshold <= 1:
            raise ValueError("Similarity threshold must be between 0 and 1.")
        if not 1 <= ttl_seconds <= 30 * 24 * 60 * 60:
            raise ValueError("Cache TTL must be between 1 second and 30 days.")
        if self.db.query(Team.id).filter(Team.id == team_id).first() is None:
            raise ValueError(f"Team {team_id} does not exist.")
        policy_values = {
            SEMANTIC_CACHE_ENABLED: 1.0 if enabled else 0.0,
            SEMANTIC_CACHE_THRESHOLD: float(similarity_threshold),
            SEMANTIC_CACHE_TTL: float(ttl_seconds),
        }
        existing = {
            policy.policy_type: policy
            for policy in self.db.query(Policy)
            .filter(
                Policy.team_id == team_id,
                Policy.policy_type.in_(tuple(policy_values)),
            )
            .all()
        }
        for policy_type, value in policy_values.items():
            policy = existing.get(policy_type)
            if policy is None:
                self.db.add(
                    Policy(team_id=team_id, policy_type=policy_type, policy_value=value)
                )
            else:
                policy.policy_value = value
        self.db.commit()

    def get_guardrail_settings(self, team_id: int) -> tuple[bool, tuple[str, ...]]:
        settings = (
            self.db.query(TeamGuardrailSettings)
            .filter(TeamGuardrailSettings.team_id == team_id)
            .one_or_none()
        )
        if settings is None:
            return True, ()
        topics = settings.blocked_topics or []
        return bool(settings.pii_redaction_enabled), tuple(str(topic) for topic in topics)

    def get_auto_model(self, team_id: int) -> str | None:
        policy = (
            self.db.query(TeamRoutingPolicy)
            .filter(TeamRoutingPolicy.team_id == team_id)
            .one_or_none()
        )
        return policy.auto_model if policy is not None else None

    def set_auto_model(self, team_id: int, model_name: str) -> TeamRoutingPolicy:
        model_name = model_name.strip()
        if not model_name or len(model_name) > 200 or model_name.casefold() == "auto":
            raise ValueError("Auto model must be a concrete model ID of at most 200 characters.")
        if self.db.query(Team.id).filter(Team.id == team_id).first() is None:
            raise ValueError(f"Team {team_id} does not exist.")
        policy = (
            self.db.query(TeamRoutingPolicy)
            .filter(TeamRoutingPolicy.team_id == team_id)
            .one_or_none()
        )
        if policy is None:
            policy = TeamRoutingPolicy(team_id=team_id, auto_model=model_name)
            self.db.add(policy)
        else:
            policy.auto_model = model_name
            policy.updated_at = datetime.now(timezone.utc)
        self.db.commit()
        self.db.refresh(policy)
        return policy

    def set_pii_redaction(self, team_id: int, enabled: bool) -> None:
        settings = self._get_or_create_guardrail_settings(team_id)
        settings.pii_redaction_enabled = enabled
        settings.updated_at = datetime.now(timezone.utc)
        self.db.commit()

    def set_blocked_topics(self, team_id: int, topics: list[str]) -> None:
        normalized = []
        seen = set()
        for topic in topics:
            value = " ".join(topic.split())
            if not value:
                continue
            if len(value) > 160:
                raise ValueError("Blocked-topic phrases must be 160 characters or fewer.")
            key = value.casefold()
            if key not in seen:
                seen.add(key)
                normalized.append(value)
        if len(normalized) > 100:
            raise ValueError("A team may configure at most 100 blocked-topic phrases.")
        settings = self._get_or_create_guardrail_settings(team_id)
        settings.blocked_topics = normalized
        settings.updated_at = datetime.now(timezone.utc)
        self.db.commit()

    def _get_or_create_guardrail_settings(self, team_id: int) -> TeamGuardrailSettings:
        if self.db.query(Team.id).filter(Team.id == team_id).first() is None:
            raise ValueError(f"Team {team_id} does not exist.")
        settings = (
            self.db.query(TeamGuardrailSettings)
            .filter(TeamGuardrailSettings.team_id == team_id)
            .one_or_none()
        )
        if settings is None:
            settings = TeamGuardrailSettings(team_id=team_id)
            self.db.add(settings)
            self.db.flush()
        return settings

    def revoke_api_key(self, key_id: int) -> bool:
        api_key = self.db.query(ApiKey).filter(ApiKey.id == key_id).one_or_none()
        if api_key is None:
            return False
        api_key.is_active = False
        api_key.revoked_at = datetime.now(timezone.utc)
        self.db.commit()
        return True
