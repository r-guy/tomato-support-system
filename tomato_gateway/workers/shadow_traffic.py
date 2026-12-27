"""Best-effort, opt-in shadow completions that never alter client responses."""

import json
import logging
import random
import time
from decimal import Decimal
from typing import Any

from fastapi import BackgroundTasks
from sqlalchemy.orm import Session

from ..billing.budgeting import (
    BudgetExceeded,
    InvalidBudgetRequest,
    PricingNotConfigured,
    UsageAccountingError,
    release_reservation,
    reserve_budget,
    settle_reservation,
)
from ..core.database import SessionLocal
from ..security.guardrails import GuardrailPolicy, redact_value, response_has_blocked_topic
from ..core.models_db import (
    ApiKey,
    ShadowResult,
    TeamGuardrailSettings,
    TeamShadowPolicy,
)
from ..providers.services import ChatService, ProviderUnavailable, UpstreamHTTPError

logger = logging.getLogger(__name__)
shadow_service = ChatService()
MAX_STORED_OUTPUT_CHARS = 12_000


def _output_text(response: Any) -> str | None:
    if not isinstance(response, dict):
        return None
    choices = response.get("choices")
    if not isinstance(choices, list) or not choices or not isinstance(choices[0], dict):
        return None
    message = choices[0].get("message")
    if not isinstance(message, dict):
        return None
    content = message.get("content")
    if isinstance(content, str):
        return content
    tool_calls = message.get("tool_calls")
    if isinstance(tool_calls, list):
        # Shadow outputs are observational only; tool calls are recorded but
        # are never executed by the gateway's shadow worker.
        return json.dumps(tool_calls, ensure_ascii=False, sort_keys=True)
    return None


def _comparison_value(value: str | None) -> str | None:
    if value is None:
        return None
    try:
        return json.dumps(json.loads(value), sort_keys=True, ensure_ascii=False)
    except (ValueError, TypeError):
        return " ".join(value.split())


def schedule_shadow_if_enabled(
    db: Session,
    background_tasks: BackgroundTasks | None,
    *,
    trace_id: str,
    team_id: int,
    api_key_id: int,
    source_model: str,
    payload: dict[str, Any],
    primary_response: dict[str, Any],
) -> bool:
    if background_tasks is None or payload.get("stream"):
        return False
    policy = (
        db.query(TeamShadowPolicy)
        .filter(TeamShadowPolicy.team_id == team_id)
        .one_or_none()
    )
    if (
        policy is None
        or not policy.enabled
        or not policy.candidate_model.strip()
        or policy.candidate_model == source_model
        or random.random() >= policy.sample_rate
    ):
        return False
    background_tasks.add_task(
        run_shadow_task,
        trace_id=trace_id,
        team_id=team_id,
        api_key_id=api_key_id,
        source_model=source_model,
        candidate_model=policy.candidate_model,
        payload=dict(payload),
        primary_output=_output_text(primary_response),
    )
    return True


def _record_result(
    db: Session,
    result: ShadowResult,
    *,
    status: str,
    error_type: str | None = None,
    provider_name: str | None = None,
    candidate_output: str | None = None,
    exact_match: bool | None = None,
    duration_ms: float | None = None,
    prompt_tokens: int = 0,
    completion_tokens: int = 0,
    cost_inr: Decimal = Decimal("0"),
) -> None:
    result.status = status
    result.error_type = error_type
    result.provider_name = provider_name
    result.candidate_output = (
        candidate_output[:MAX_STORED_OUTPUT_CHARS] if candidate_output is not None else None
    )
    result.exact_match = exact_match
    result.duration_ms = duration_ms
    result.prompt_tokens = prompt_tokens
    result.completion_tokens = completion_tokens
    result.cost_inr = cost_inr
    db.commit()


def run_shadow_task(
    *,
    trace_id: str,
    team_id: int,
    api_key_id: int,
    source_model: str,
    candidate_model: str,
    payload: dict[str, Any],
    primary_output: str | None,
) -> None:
    """Run one candidate call off the response path and persist its comparison."""
    db = SessionLocal()
    result = ShadowResult(
        trace_id=trace_id,
        team_id=team_id,
        api_key_id=api_key_id,
        source_model=source_model,
        candidate_model=candidate_model,
        status="running",
        primary_output=(
            str(redact_value(primary_output, GuardrailPolicy(pii_redaction_enabled=True)))
            [:MAX_STORED_OUTPUT_CHARS]
            if primary_output is not None
            else None
        ),
    )
    db.add(result)
    try:
        db.commit()
        db.refresh(result)

        api_key = db.query(ApiKey).filter(ApiKey.id == api_key_id).one_or_none()
        if api_key is None:
            _record_result(db, result, status="skipped", error_type="api_key_unavailable")
            return

        settings = (
            db.query(TeamGuardrailSettings)
            .filter(TeamGuardrailSettings.team_id == team_id)
            .one_or_none()
        )
        blocked_topics = tuple(str(topic) for topic in (settings.blocked_topics or [])) if settings else ()
        policy = GuardrailPolicy(pii_redaction_enabled=True, blocked_topics=blocked_topics)

        shadow_payload = dict(payload)
        shadow_payload["model"] = candidate_model
        shadow_payload.pop("stream", None)
        shadow_payload.pop("stream_options", None)
        # Apply PII redaction to shadow input even when the source team's
        # normal chat policy has opted out: shadow data is retained for review.
        from ..security.guardrails import sanitize_request_payload

        shadow_payload = sanitize_request_payload(shadow_payload, policy)
        if response_has_blocked_topic(shadow_payload, policy):
            _record_result(db, result, status="skipped", error_type="blocked_input")
            return

        reservation = reserve_budget(
            db,
            api_key,
            shadow_payload,
            shadow_service.provider_names,
        )
        totals: dict[str, Any] = {
            "provider_name": None,
            "prompt_tokens": 0,
            "completion_tokens": 0,
            "cost_inr": Decimal("0"),
        }

        def on_usage(provider_name: str, _model: str, usage: dict[str, Any] | None):
            usage_db = SessionLocal()
            try:
                settled = settle_reservation(
                    usage_db,
                    reservation.request_id,
                    provider_name,
                    usage,
                )
                if settled:
                    totals.update(
                        provider_name=provider_name,
                        prompt_tokens=settled["prompt_tokens"],
                        completion_tokens=settled["completion_tokens"],
                        cost_inr=Decimal(str(settled["cost_inr"])),
                    )
            except Exception as exc:
                usage_db.rollback()
                raise UsageAccountingError("Shadow usage could not be recorded.") from exc
            finally:
                usage_db.close()

        started = time.perf_counter()
        try:
            response_body = shadow_service.complete(shadow_payload, on_usage=on_usage)
        except ProviderUnavailable:
            release_reservation(db, reservation.request_id)
            _record_result(
                db,
                result,
                status="failed",
                error_type="provider_unavailable",
                duration_ms=(time.perf_counter() - started) * 1000,
            )
            return
        except UpstreamHTTPError as exc:
            release_reservation(db, reservation.request_id)
            _record_result(
                db,
                result,
                status="failed",
                error_type=f"upstream_http_{exc.status_code}",
                duration_ms=(time.perf_counter() - started) * 1000,
            )
            return
        except UsageAccountingError:
            _record_result(
                db,
                result,
                status="failed",
                error_type="usage_accounting_error",
                duration_ms=(time.perf_counter() - started) * 1000,
                **totals,
            )
            return

        candidate_output = _output_text(response_body)
        if candidate_output is None:
            _record_result(
                db,
                result,
                status="failed",
                error_type="invalid_response",
                duration_ms=(time.perf_counter() - started) * 1000,
                **totals,
            )
            return
        safe_output = str(redact_value(candidate_output, policy))
        if response_has_blocked_topic(safe_output, policy):
            _record_result(
                db,
                result,
                status="blocked_output",
                error_type="blocked_output",
                duration_ms=(time.perf_counter() - started) * 1000,
                **totals,
            )
            return
        primary_safe = (
            str(redact_value(primary_output, policy)) if primary_output is not None else None
        )
        exact_match = (
            _comparison_value(primary_safe) == _comparison_value(safe_output)
            if primary_safe is not None
            else None
        )
        _record_result(
            db,
            result,
            status="completed",
            candidate_output=safe_output,
            exact_match=exact_match,
            duration_ms=(time.perf_counter() - started) * 1000,
            **totals,
        )
    except BudgetExceeded:
        _record_result(db, result, status="skipped", error_type="budget_exceeded")
    except PricingNotConfigured:
        _record_result(db, result, status="skipped", error_type="pricing_not_configured")
    except InvalidBudgetRequest:
        _record_result(db, result, status="skipped", error_type="invalid_budget_request")
    except Exception:
        db.rollback()
        logger.exception("Shadow run failed for trace %s.", trace_id)
        try:
            result = db.query(ShadowResult).filter(ShadowResult.trace_id == trace_id).one_or_none()
            if result is not None:
                _record_result(db, result, status="failed", error_type="shadow_error")
        except Exception:
            db.rollback()
    finally:
        db.close()
