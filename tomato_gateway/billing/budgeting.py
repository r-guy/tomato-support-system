import json
import os
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal, ROUND_UP
from typing import Any

from sqlalchemy import update
from sqlalchemy.orm import Session

from ..core.models_db import (
    ApiKey,
    BudgetReservation,
    ModelPricing,
    Team,
    UsageRecord,
)

MONEY_QUANTUM = Decimal("0.00000001")
ONE_MILLION = Decimal(1_000_000)


def budget_enabled() -> bool:
    """Whether INR caps should block calls; defaults on to fail safely."""
    raw = os.getenv("USE_BUDGET", "true").strip().lower()
    if raw not in {"true", "false"}:
        raise ValueError("USE_BUDGET must be set to 'true' or 'false'.")
    return raw == "true"


class BudgetExceeded(Exception):
    pass


class PricingNotConfigured(Exception):
    pass


class InvalidBudgetRequest(Exception):
    pass


class UsageAccountingError(Exception):
    pass


@dataclass(frozen=True)
class ReservationInfo:
    request_id: str
    estimated_input_tokens: int
    reserved_completion_tokens: int
    reserved_amount_inr: Decimal


def _money(value: Decimal) -> Decimal:
    return value.quantize(MONEY_QUANTUM, rounding=ROUND_UP)


def _request_token_caps(payload: dict[str, Any]) -> tuple[int, int]:
    default_completion = max(1, int(os.getenv("TOMATO_DEFAULT_MAX_TOKENS", "1024")))
    absolute_maximum = max(
        default_completion,
        int(os.getenv("TOMATO_MAX_COMPLETION_TOKENS", "8192")),
    )
    supplied = [
        payload[key]
        for key in ("max_tokens", "max_completion_tokens")
        if payload.get(key) is not None
    ]
    try:
        completion_cap = max(int(value) for value in supplied) if supplied else default_completion
    except (TypeError, ValueError) as exc:
        raise InvalidBudgetRequest("Token limit must be a positive integer.") from exc
    if completion_cap < 1:
        raise InvalidBudgetRequest("Token limit must be a positive integer.")
    if completion_cap > absolute_maximum:
        raise InvalidBudgetRequest(
            f"Requested completion token limit exceeds the gateway maximum ({absolute_maximum})."
        )
    return completion_cap, absolute_maximum


def _estimated_input_tokens(payload: dict[str, Any]) -> int:
    # UTF-8 bytes are a conservative upper bound for byte-fallback tokenizers;
    # add per-message and framing overhead for provider chat templates.
    serialized = json.dumps(payload, ensure_ascii=False, separators=(",", ":"), default=str)
    message_count = len(payload.get("messages", []))
    return max(1, len(serialized.encode("utf-8")) + 16 * message_count + 32)


def _cost(
    input_tokens: int,
    output_tokens: int,
    input_rate: Decimal,
    output_rate: Decimal,
) -> tuple[Decimal, Decimal, Decimal]:
    input_cost = _money(Decimal(input_tokens) * input_rate / ONE_MILLION)
    output_cost = _money(Decimal(output_tokens) * output_rate / ONE_MILLION)
    return input_cost, output_cost, input_cost + output_cost


def reserve_budget(
    db: Session,
    api_key: ApiKey,
    payload: dict[str, Any],
    provider_names: list[str] | tuple[str, ...],
    request_id: str | None = None,
    additional_input_tokens: int = 0,
) -> ReservationInfo:
    """Create an accounting reservation, enforcing the INR cap when enabled.

    With USE_BUDGET=false, calls still get a zero-value reservation so provider
    token usage can be recorded, but neither pricing nor team budget is required.
    """
    model_name = str(payload.get("model", "")).strip()
    providers = tuple(dict.fromkeys(provider_names))
    if not model_name:
        raise InvalidBudgetRequest("A model name is required.")
    if not providers:
        raise PricingNotConfigured("No LLM provider is configured.")

    completion_cap, _ = _request_token_caps(payload)
    if "max_tokens" not in payload and "max_completion_tokens" not in payload:
        payload["max_tokens"] = completion_cap
    if payload.get("stream"):
        options = payload.get("stream_options") or {}
        if not isinstance(options, dict):
            raise InvalidBudgetRequest("stream_options must be an object.")
        payload["stream_options"] = {**options, "include_usage": True}

    if additional_input_tokens < 0:
        raise InvalidBudgetRequest("Additional input token reservation cannot be negative.")
    estimated_prompt_tokens = _estimated_input_tokens(payload) + additional_input_tokens
    enforce_budget = budget_enabled()
    if enforce_budget:
        rows = (
            db.query(ModelPricing)
            .filter(
                ModelPricing.model_name == model_name,
                ModelPricing.provider_name.in_(providers),
            )
            .all()
        )
        pricing = {row.provider_name: row for row in rows}
        missing = [provider for provider in providers if provider not in pricing]
        if missing:
            raise PricingNotConfigured(
                "Pricing is not configured for this model on: " + ", ".join(missing)
            )

        # Reserve using the most expensive configured route, including fallback.
        reserve_breakdown = max(
            (
                _cost(
                    estimated_prompt_tokens,
                    completion_cap,
                    pricing[provider].input_inr_per_million,
                    pricing[provider].output_inr_per_million,
                )
                for provider in providers
            ),
            key=lambda item: item[2],
        )
        reserved_input, reserved_output, reserved_total = reserve_breakdown
    else:
        reserved_input = reserved_output = reserved_total = Decimal("0")

    team = db.query(Team).filter(Team.id == api_key.team_id).one_or_none()
    if team is None:
        raise BudgetExceeded("API key has no active team.")

    if enforce_budget:
        # The conditional update is atomic on Postgres: concurrent calls cannot
        # reserve the same remaining budget.
        result = db.execute(
            update(Team)
            .where(
                Team.id == team.id,
                Team.current_spend + Team.reserved_spend + reserved_total <= Team.budget_limit,
            )
            .values(reserved_spend=Team.reserved_spend + reserved_total)
        )
        if result.rowcount != 1:
            db.rollback()
            raise BudgetExceeded("Team budget would be exceeded by this request.")

    request_id = request_id or str(uuid.uuid4())
    db.add(
        BudgetReservation(
            request_id=request_id,
            team_id=team.id,
            api_key_id=api_key.id,
            model_name=model_name,
            reserved_input_inr=reserved_input,
            reserved_output_inr=reserved_output,
            reserved_amount_inr=reserved_total,
            estimated_input_tokens=estimated_prompt_tokens,
            reserved_completion_tokens=completion_cap,
            status="reserved",
        )
    )
    db.commit()
    return ReservationInfo(
        request_id=request_id,
        estimated_input_tokens=estimated_prompt_tokens,
        reserved_completion_tokens=completion_cap,
        reserved_amount_inr=reserved_total,
    )


def _provider_token_counts(usage: dict[str, Any] | None) -> tuple[int, int] | None:
    if not isinstance(usage, dict):
        return None
    input_value = usage.get("prompt_tokens", usage.get("input_tokens"))
    output_value = usage.get("completion_tokens", usage.get("output_tokens"))
    try:
        input_tokens = int(input_value)
        output_tokens = int(output_value)
    except (TypeError, ValueError):
        return None
    if input_tokens < 0 or output_tokens < 0:
        return None
    return input_tokens, output_tokens


def settle_reservation(
    db: Session,
    request_id: str,
    provider_name: str,
    usage: dict[str, Any] | None,
) -> dict[str, Any] | None:
    reservation = (
        db.query(BudgetReservation)
        .filter(BudgetReservation.request_id == request_id)
        .with_for_update()
        .one_or_none()
    )
    if reservation is None or reservation.status != "reserved":
        existing = db.query(UsageRecord).filter(UsageRecord.request_id == request_id).one_or_none()
        if existing is None:
            return None
        return {
            "prompt_tokens": existing.prompt_tokens,
            "completion_tokens": existing.completion_tokens,
            "total_tokens": existing.total_tokens,
            "cost_inr": existing.total_cost_inr,
            "usage_source": existing.usage_source,
        }

    token_counts = _provider_token_counts(usage)
    if token_counts is None:
        prompt_tokens = reservation.estimated_input_tokens
        completion_tokens = reservation.reserved_completion_tokens
        input_cost = reservation.reserved_input_inr
        output_cost = reservation.reserved_output_inr
        total_cost = reservation.reserved_amount_inr
        usage_source = "reserved_max"
    else:
        prompt_tokens, completion_tokens = token_counts
        usage_source = "provider"
        if reservation.reserved_amount_inr == 0:
            # Zero reservations are created only when budget enforcement is off
            # (or the configured route is explicitly free). Preserve token
            # counts without inventing a charge or requiring price rows.
            input_cost = output_cost = total_cost = Decimal("0")
        else:
            pricing = (
                db.query(ModelPricing)
                .filter(
                    ModelPricing.provider_name == provider_name,
                    ModelPricing.model_name == reservation.model_name,
                )
                .one_or_none()
            )
            if pricing is None:
                raise UsageAccountingError(
                    f"Pricing missing for actual provider {provider_name} and model {reservation.model_name}."
                )
            input_cost, output_cost, total_cost = _cost(
                prompt_tokens,
                completion_tokens,
                pricing.input_inr_per_million,
                pricing.output_inr_per_million,
            )

    db.add(
        UsageRecord(
            request_id=request_id,
            team_id=reservation.team_id,
            api_key_id=reservation.api_key_id,
            provider_name=provider_name,
            model_name=reservation.model_name,
            prompt_tokens=prompt_tokens,
            completion_tokens=completion_tokens,
            total_tokens=prompt_tokens + completion_tokens,
            input_cost_inr=input_cost,
            output_cost_inr=output_cost,
            total_cost_inr=total_cost,
            usage_source=usage_source,
        )
    )
    db.execute(
        update(Team)
        .where(Team.id == reservation.team_id)
        .values(
            current_spend=Team.current_spend + total_cost,
            reserved_spend=Team.reserved_spend - reservation.reserved_amount_inr,
        )
    )
    reservation.status = "settled"
    reservation.settled_at = datetime.now(timezone.utc)
    db.commit()
    return {
        "prompt_tokens": prompt_tokens,
        "completion_tokens": completion_tokens,
        "total_tokens": prompt_tokens + completion_tokens,
        "cost_inr": total_cost,
        "usage_source": usage_source,
    }


def release_reservation(db: Session, request_id: str) -> None:
    reservation = (
        db.query(BudgetReservation)
        .filter(BudgetReservation.request_id == request_id)
        .with_for_update()
        .one_or_none()
    )
    if reservation is None or reservation.status != "reserved":
        return
    db.execute(
        update(Team)
        .where(Team.id == reservation.team_id)
        .values(reserved_spend=Team.reserved_spend - reservation.reserved_amount_inr)
    )
    reservation.status = "released"
    reservation.settled_at = datetime.now(timezone.utc)
    db.commit()
