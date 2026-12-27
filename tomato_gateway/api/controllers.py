import json
import logging
import uuid
from decimal import Decimal
from typing import Any

from fastapi import APIRouter, BackgroundTasks, Depends, Header, HTTPException, Request
from fastapi.responses import JSONResponse, StreamingResponse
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
from ..core.database import SessionLocal, get_db
from ..security.auth import enforce_rate_limit
from ..security.guardrails import (
    GuardrailPolicy,
    get_json_schema,
    guard_stream,
    redact_response,
    request_has_blocked_topic,
    response_has_blocked_topic,
    sanitize_request_payload,
    validate_json_response,
)
from ..core.models import ChatCompletionRequest, request_payload
from ..core.models_db import ApiKey
from ..storage.repositories_db import ControlPlaneRepository
from ..storage.semantic_cache import SemanticCache
from ..providers.services import ChatService, ProviderUnavailable, UpstreamHTTPError
from ..workers.shadow_traffic import schedule_shadow_if_enabled

router = APIRouter()
service = ChatService()
semantic_cache = SemanticCache()
logger = logging.getLogger(__name__)


def _gateway_error_response(
    exc: Exception,
    guardrail_policy: GuardrailPolicy | None = None,
) -> JSONResponse:
    if isinstance(exc, UpstreamHTTPError):
        # Return a bounded provider error body while preserving its HTTP status.
        try:
            body = json.loads(exc.body)
        except (ValueError, TypeError):
            body = {"error": {"message": exc.body or "Provider request failed."}}
        if guardrail_policy is not None:
            body = redact_response(body, guardrail_policy)
        return JSONResponse(status_code=exc.status_code, content=body)
    if isinstance(exc, ProviderUnavailable):
        return JSONResponse(
            status_code=503,
            content={"error": {"message": str(exc), "type": "service_unavailable"}},
        )
    raise exc


def _release_reservation(request_id: str | None) -> None:
    if not request_id:
        return
    usage_db = SessionLocal()
    try:
        release_reservation(usage_db, request_id)
    except Exception:
        usage_db.rollback()
        logger.exception("Could not release usage reservation %s", request_id)
    finally:
        usage_db.close()


def _on_usage_for(reservation, trace_attributes, aggregate: dict[str, Any]):
    def on_usage(provider_name: str, _model: str, usage: dict | None) -> None:
        usage_db = SessionLocal()
        try:
            summary = settle_reservation(usage_db, reservation.request_id, provider_name, usage)
            if summary is not None:
                aggregate["prompt_tokens"] += summary["prompt_tokens"]
                aggregate["completion_tokens"] += summary["completion_tokens"]
                aggregate["total_tokens"] += summary["total_tokens"]
                aggregate["cost_inr"] += Decimal(str(summary["cost_inr"]))
                aggregate["sources"].add(summary["usage_source"])
                if trace_attributes is not None:
                    trace_attributes.update(
                        provider_name=provider_name,
                        prompt_tokens=aggregate["prompt_tokens"],
                        completion_tokens=aggregate["completion_tokens"],
                        total_tokens=aggregate["total_tokens"],
                        cost_inr=aggregate["cost_inr"],
                        usage_source=(
                            "reserved_max"
                            if "reserved_max" in aggregate["sources"]
                            else "provider"
                        ),
                    )
        except Exception as exc:
            usage_db.rollback()
            logger.exception("Could not settle usage reservation %s", reservation.request_id)
            raise UsageAccountingError("Usage could not be recorded.") from exc
        finally:
            usage_db.close()

    return on_usage


def _repair_instruction(schema: dict[str, Any]) -> str:
    return (
        "Repair the preceding response. Return only JSON that satisfies this "
        "JSON Schema; do not add prose:\n"
        + json.dumps(schema, separators=(",", ":"), ensure_ascii=False)
    )


def _repair_payload(payload: dict[str, Any], result: dict[str, Any], schema: dict[str, Any]):
    repaired = dict(payload)
    repaired["messages"] = list(payload.get("messages", []))
    content = ""
    choices = result.get("choices")
    if isinstance(choices, list) and choices and isinstance(choices[0], dict):
        message = choices[0].get("message")
        if isinstance(message, dict) and isinstance(message.get("content"), str):
            content = message["content"]
    repaired["messages"].extend(
        [
            {"role": "assistant", "content": content},
            {"role": "user", "content": _repair_instruction(schema)},
        ]
    )
    return repaired


def _policy_error(message: str, status_code: int) -> JSONResponse:
    return JSONResponse(
        status_code=status_code,
        content={"error": {"message": message, "type": "content_policy_violation"}},
    )


@router.post("/v1/chat/completions")
def chat_completions(
    request: Request,
    chat_req: ChatCompletionRequest,
    api_key: ApiKey = Depends(enforce_rate_limit),
    x_tomato_chaos: str | None = Header(default=None, alias="X-Tomato-Chaos"),
    db: Session = Depends(get_db),
    background_tasks: BackgroundTasks = None,
):
    chaos_requested = (x_tomato_chaos or "").strip().lower() == "true"
    if chaos_requested and not service.chaos_enabled:
        raise HTTPException(
            status_code=403,
            detail="Chaos hook is disabled. Set TOMATO_CHAOS_ENABLED=true to enable it.",
        )

    original_payload = request_payload(chat_req)
    requested_model = str(original_payload.get("model", ""))
    if requested_model.casefold() == "auto":
        try:
            auto_model = ControlPlaneRepository(db).get_auto_model(api_key.team_id)
        except Exception:
            db.rollback()
            logger.exception("Could not load team model-routing policy.")
            return JSONResponse(
                status_code=503,
                content={"error": {"message": "Team routing policy is unavailable.", "type": "routing_policy_unavailable"}},
            )
        if not auto_model:
            return JSONResponse(
                status_code=400,
                content={"error": {"message": "This team has no model configured for model='auto'.", "type": "auto_model_not_configured"}},
            )
        original_payload["model"] = auto_model
    trace_attributes = getattr(request.state, "tomato_trace_attributes", None)
    if trace_attributes is not None:
        trace_attributes.update(
            team_id=api_key.team_id,
            api_key_id=api_key.id,
            model_name=str(original_payload.get("model", "")),
            stream=bool(original_payload.get("stream")),
        )

    try:
        pii_redaction_enabled, blocked_topics = ControlPlaneRepository(
            db
        ).get_guardrail_settings(api_key.team_id)
    except Exception:
        db.rollback()
        logger.exception("Could not load team guardrail policy.")
        return JSONResponse(
            status_code=503,
            content={"error": {"message": "Team safety policy is unavailable.", "type": "safety_policy_unavailable"}},
        )
    guardrail_policy = GuardrailPolicy(
        pii_redaction_enabled=pii_redaction_enabled,
        blocked_topics=blocked_topics,
    )

    if request_has_blocked_topic(original_payload, guardrail_policy):
        return _policy_error("Request blocked by team safety policy.", 400)

    payload = sanitize_request_payload(original_payload, guardrail_policy)
    try:
        json_schema = get_json_schema(payload)
    except ValueError as exc:
        return JSONResponse(
            status_code=400,
            content={"error": {"message": str(exc), "type": "invalid_json_schema"}},
        )
    if json_schema is not None and payload.get("stream"):
        return JSONResponse(
            status_code=400,
            content={
                "error": {
                    "message": "JSON Schema validation is not supported for streaming responses.",
                    "type": "invalid_request_error",
                }
            },
        )

    if trace_attributes is not None:
        trace_attributes["pii_redaction_enabled"] = pii_redaction_enabled

    cache_lookup = semantic_cache.lookup(
        db,
        api_key.team_id,
        payload,
        bypass=chaos_requested,
    )
    cached_response = cache_lookup.response
    cache_candidate_valid = cached_response is not None
    if cached_response is not None:
        cached_response = redact_response(cached_response, guardrail_policy)
        if response_has_blocked_topic(cached_response, guardrail_policy):
            cache_candidate_valid = False
        if json_schema is not None and not validate_json_response(cached_response, json_schema):
            cache_candidate_valid = False
    if trace_attributes is not None:
        trace_attributes.update(
            cache_hit=cache_candidate_valid,
            cache_layer=cache_lookup.layer if cache_candidate_valid else None,
            cache_similarity=cache_lookup.similarity if cache_candidate_valid else None,
        )
    if cache_candidate_valid:
        if trace_attributes is not None:
            trace_attributes.update(
                provider_name="semantic_cache",
                prompt_tokens=0,
                completion_tokens=0,
                total_tokens=0,
                cost_inr=0,
                usage_source="cache",
            )
        return JSONResponse(
            content=cached_response,
            headers={"X-Tomato-Cache": cache_lookup.layer or "hit"},
        )

    reservation = None
    repair_reservation = None
    try:
        reservation = reserve_budget(
            db,
            api_key,
            payload,
            service.provider_names,
            request_id=getattr(request.state, "tomato_trace_id", None),
        )
        if json_schema is not None:
            repair_reservation_payload = dict(payload)
            repair_reservation_payload["messages"] = list(payload.get("messages", [])) + [
                {"role": "user", "content": _repair_instruction(json_schema)}
            ]
            repair_reservation = reserve_budget(
                db,
                api_key,
                repair_reservation_payload,
                service.provider_names,
                request_id=str(uuid.uuid4()),
                additional_input_tokens=reservation.reserved_completion_tokens,
            )
    except BudgetExceeded as exc:
        _release_reservation(reservation.request_id if reservation else None)
        return JSONResponse(
            status_code=429,
            content={"error": {"message": str(exc), "type": "budget_exceeded"}},
        )
    except PricingNotConfigured as exc:
        _release_reservation(reservation.request_id if reservation else None)
        return JSONResponse(
            status_code=503,
            content={"error": {"message": str(exc), "type": "pricing_not_configured"}},
        )
    except InvalidBudgetRequest as exc:
        _release_reservation(reservation.request_id if reservation else None)
        return JSONResponse(
            status_code=400,
            content={"error": {"message": str(exc), "type": "invalid_request_error"}},
        )
    except Exception:
        db.rollback()
        _release_reservation(reservation.request_id if reservation else None)
        logger.exception("Could not reserve budget for the request.")
        return JSONResponse(
            status_code=503,
            content={"error": {"message": "Could not reserve request budget.", "type": "budget_reservation_error"}},
        )

    usage_aggregate = {
        "prompt_tokens": 0,
        "completion_tokens": 0,
        "total_tokens": 0,
        "cost_inr": Decimal("0"),
        "sources": set(),
    }

    try:
        if payload.get("stream"):
            result = service.open_stream(
                payload,
                chaos=chaos_requested,
                on_usage=_on_usage_for(reservation, trace_attributes, usage_aggregate),
            )
            return StreamingResponse(
                guard_stream(service.stream_content(result), guardrail_policy),
                media_type="text/event-stream",
                headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
            )

        result = service.complete(
            payload,
            chaos=chaos_requested,
            on_usage=_on_usage_for(reservation, trace_attributes, usage_aggregate),
        )
        if not isinstance(result, dict):
            _release_reservation(repair_reservation.request_id if repair_reservation else None)
            return _policy_error("Provider returned an invalid response.", 502)
        result = redact_response(result, guardrail_policy)
        if response_has_blocked_topic(result, guardrail_policy):
            _release_reservation(repair_reservation.request_id if repair_reservation else None)
            return _policy_error("Output blocked by team safety policy.", 502)

        if json_schema is not None and not validate_json_response(result, json_schema):
            if repair_reservation is None:
                return _policy_error("Could not reserve budget for schema repair.", 503)
            repaired_payload = _repair_payload(payload, result, json_schema)
            result = service.complete(
                repaired_payload,
                chaos=False,
                on_usage=_on_usage_for(repair_reservation, trace_attributes, usage_aggregate),
            )
            if not isinstance(result, dict):
                return _policy_error("Provider returned an invalid repaired response.", 502)
            result = redact_response(result, guardrail_policy)
            if response_has_blocked_topic(result, guardrail_policy):
                return _policy_error("Output blocked by team safety policy.", 502)
            if not validate_json_response(result, json_schema):
                return _policy_error("Provider response did not satisfy the requested JSON Schema.", 502)
        else:
            _release_reservation(repair_reservation.request_id if repair_reservation else None)

        try:
            semantic_cache.store(db, cache_lookup.context, result)
        except Exception:
            db.rollback()
            logger.warning("Semantic-cache write failed; returning provider response.", exc_info=True)
        if not payload.get("stream") and background_tasks is not None:
            try:
                scheduled = schedule_shadow_if_enabled(
                    db,
                    background_tasks,
                    trace_id=getattr(request.state, "tomato_trace_id", str(uuid.uuid4())),
                    team_id=api_key.team_id,
                    api_key_id=api_key.id,
                    source_model=str(payload.get("model", "")),
                    payload=payload,
                    primary_response=result,
                )
                if trace_attributes is not None:
                    trace_attributes["shadow_scheduled"] = scheduled
            except Exception:
                db.rollback()
                logger.warning("Could not schedule optional shadow request.", exc_info=True)
        return result
    except (ProviderUnavailable, UpstreamHTTPError) as exc:
        _release_reservation(reservation.request_id if reservation else None)
        _release_reservation(repair_reservation.request_id if repair_reservation else None)
        return _gateway_error_response(exc, guardrail_policy)
    except UsageAccountingError as exc:
        _release_reservation(repair_reservation.request_id if repair_reservation else None)
        return JSONResponse(
            status_code=503,
            content={"error": {"message": str(exc), "type": "usage_accounting_error"}},
        )


@router.get("/health")
def health_check():
    return {"status": "healthy"}
