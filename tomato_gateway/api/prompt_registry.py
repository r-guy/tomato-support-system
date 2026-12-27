"""Team-scoped prompt registry and cost-accounted comparative evaluations."""

import json
import logging
import re
import time
import uuid
from datetime import datetime, timezone
from decimal import Decimal
from typing import Any

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Response, status
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator
from sqlalchemy.exc import IntegrityError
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
    redact_value,
    redact_response,
    request_has_blocked_topic,
    response_has_blocked_topic,
    sanitize_request_payload,
)
from ..core.models_db import (
    ApiKey,
    EvaluationCase,
    EvaluationDataset,
    EvaluationResult,
    EvaluationRun,
    PromptVersion,
    RegisteredPrompt,
)
from ..storage.repositories_db import ControlPlaneRepository
from ..providers.services import ChatService, ProviderUnavailable, UpstreamHTTPError

router = APIRouter()
eval_service = ChatService()
logger = logging.getLogger(__name__)

_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,119}$")
_VARIABLE_RE = re.compile(r"\{\{\s*([A-Za-z_][A-Za-z0-9_]*)\s*\}\}")


class PromptVersionInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    messages: list[dict[str, Any]] = Field(min_length=1, max_length=50)
    change_note: str = Field(default="", max_length=500)

    @field_validator("messages")
    @classmethod
    def valid_messages(cls, value):
        for item in value:
            if not isinstance(item, dict) or item.get("role") not in {
                "system",
                "developer",
                "user",
                "assistant",
                "tool",
            }:
                raise ValueError("Each message must be an object with a supported role.")
            if "content" not in item and item.get("role") != "assistant":
                raise ValueError("Each non-assistant prompt message must include content.")
        return value


class PromptCreate(PromptVersionInput):
    name: str = Field(min_length=1, max_length=120)
    description: str = Field(default="", max_length=500)

    @field_validator("name")
    @classmethod
    def valid_name(cls, value):
        value = value.strip()
        if not _NAME_RE.fullmatch(value):
            raise ValueError("Prompt name must use letters, digits, dot, underscore, or hyphen.")
        return value


class PromptVersionCreate(PromptVersionInput):
    activate: bool = False


class EvalCaseInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    case_key: str = Field(min_length=1, max_length=120)
    inputs: dict[str, Any]
    expected_output: Any | None = None

    @field_validator("case_key")
    @classmethod
    def clean_case_key(cls, value):
        value = value.strip()
        if not value:
            raise ValueError("Case key cannot be empty.")
        return value


class DatasetCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str = Field(min_length=1, max_length=120)
    description: str = Field(default="", max_length=500)
    cases: list[EvalCaseInput] = Field(min_length=1, max_length=500)

    @field_validator("name")
    @classmethod
    def valid_name(cls, value):
        value = value.strip()
        if not _NAME_RE.fullmatch(value):
            raise ValueError("Dataset name must use letters, digits, dot, underscore, or hyphen.")
        return value

    @model_validator(mode="after")
    def unique_case_keys(self):
        keys = [case.case_key for case in self.cases]
        if len(set(keys)) != len(keys):
            raise ValueError("Dataset case keys must be unique.")
        return self


class PromptReference(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str = Field(min_length=1, max_length=120)
    version: int | None = Field(default=None, ge=1)


class EvaluationRunInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    dataset: str = Field(min_length=1, max_length=120)
    prompt_a: PromptReference
    prompt_b: PromptReference
    models: list[str] = Field(min_length=1, max_length=3)
    max_cases: int = Field(default=5, ge=1, le=10)
    max_tokens: int = Field(default=256, ge=1, le=2048)

    @field_validator("models")
    @classmethod
    def unique_models(cls, values):
        clean = [value.strip() for value in values]
        if any(not value or len(value) > 200 for value in clean):
            raise ValueError("Model names must be non-empty and at most 200 characters.")
        if len(set(clean)) != len(clean):
            raise ValueError("Model names must not contain duplicates.")
        return clean


def _policy_for_team(db: Session, team_id: int) -> GuardrailPolicy:
    try:
        pii_enabled, blocked_topics = ControlPlaneRepository(db).get_guardrail_settings(team_id)
    except Exception as exc:
        db.rollback()
        raise HTTPException(
            status_code=503,
            detail="Team safety policy is unavailable.",
        ) from exc
    return GuardrailPolicy(pii_redaction_enabled=pii_enabled, blocked_topics=blocked_topics)


def _require_name(value: str) -> str:
    if not _NAME_RE.fullmatch(value):
        raise HTTPException(status_code=422, detail="Invalid registry name.")
    return value


def _variables(messages: Any) -> list[str]:
    found = set()

    def visit(value):
        if isinstance(value, str):
            found.update(_VARIABLE_RE.findall(value))
        elif isinstance(value, dict):
            for child in value.values():
                visit(child)
        elif isinstance(value, list):
            for child in value:
                visit(child)

    visit(messages)
    return sorted(found)


def _render_value(value: Any, inputs: dict[str, Any]) -> Any:
    if isinstance(value, str):
        def substitute(match):
            name = match.group(1)
            if name not in inputs:
                raise KeyError(name)
            replacement = inputs[name]
            if isinstance(replacement, str):
                return replacement
            return json.dumps(replacement, ensure_ascii=False, separators=(",", ":"))

        return _VARIABLE_RE.sub(substitute, value)
    if isinstance(value, dict):
        return {key: _render_value(item, inputs) for key, item in value.items()}
    if isinstance(value, list):
        return [_render_value(item, inputs) for item in value]
    return value


def _render_messages(version: PromptVersion, inputs: dict[str, Any]) -> list[dict[str, Any]]:
    missing = set(version.input_variables) - set(inputs)
    if missing:
        raise ValueError("missing_prompt_variables")
    rendered = _render_value(version.messages_template, inputs)
    if not isinstance(rendered, list):
        raise ValueError("invalid_prompt_template")
    return rendered


def _resolve_prompt_version(
    db: Session,
    team_id: int,
    reference: PromptReference,
) -> tuple[RegisteredPrompt, PromptVersion]:
    name = _require_name(reference.name)
    prompt = (
        db.query(RegisteredPrompt)
        .filter(RegisteredPrompt.team_id == team_id, RegisteredPrompt.name == name)
        .one_or_none()
    )
    if prompt is None:
        raise HTTPException(status_code=404, detail=f"Prompt {name!r} was not found.")
    version_number = reference.version or prompt.active_version
    if version_number is None:
        raise HTTPException(status_code=409, detail=f"Prompt {name!r} has no active version.")
    version = (
        db.query(PromptVersion)
        .filter(
            PromptVersion.prompt_id == prompt.id,
            PromptVersion.version == version_number,
        )
        .one_or_none()
    )
    if version is None:
        raise HTTPException(status_code=404, detail="Prompt version was not found.")
    return prompt, version


def _extract_output_text(response_body: Any) -> str | None:
    choices = response_body.get("choices") if isinstance(response_body, dict) else None
    if not isinstance(choices, list) or not choices or not isinstance(choices[0], dict):
        return None
    message = choices[0].get("message")
    content = message.get("content") if isinstance(message, dict) else None
    return content if isinstance(content, str) else None


def _exact_match(output: str | None, expected: Any) -> bool | None:
    if output is None or expected is None:
        return None
    if isinstance(expected, str):
        return " ".join(output.split()) == " ".join(expected.split())
    try:
        return json.loads(output) == expected
    except (ValueError, TypeError):
        return False


def _error_result(
    *,
    run_id: str,
    case: EvaluationCase,
    prompt_version: PromptVersion,
    variant: str,
    model_name: str,
    error_type: str,
    duration_ms: float = 0.0,
    provider_name: str | None = None,
    prompt_tokens: int = 0,
    completion_tokens: int = 0,
    cost_inr: Decimal = Decimal("0"),
) -> EvaluationResult:
    return EvaluationResult(
        run_id=run_id,
        case_id=case.id,
        prompt_version_id=prompt_version.id,
        variant=variant,
        model_name=model_name,
        provider_name=provider_name,
        error_type=error_type,
        duration_ms=duration_ms,
        prompt_tokens=prompt_tokens,
        completion_tokens=completion_tokens,
        cost_inr=cost_inr,
    )


def _on_eval_usage(reservation_id: str, totals: dict[str, Any]):
    def callback(provider_name: str, _model: str, usage: dict[str, Any] | None):
        usage_db = SessionLocal()
        try:
            summary = settle_reservation(usage_db, reservation_id, provider_name, usage)
            if summary:
                totals["provider_name"] = provider_name
                totals["prompt_tokens"] = summary["prompt_tokens"]
                totals["completion_tokens"] = summary["completion_tokens"]
                totals["cost_inr"] = Decimal(str(summary["cost_inr"]))
        except Exception as exc:
            usage_db.rollback()
            raise UsageAccountingError("Evaluation usage could not be recorded.") from exc
        finally:
            usage_db.close()

    return callback


def _run_one_evaluation(
    *,
    db: Session,
    api_key: ApiKey,
    run_id: str,
    case: EvaluationCase,
    prompt_version: PromptVersion,
    variant: str,
    model_name: str,
    max_tokens: int,
    policy: GuardrailPolicy,
) -> tuple[EvaluationResult, bool]:
    started = time.perf_counter()
    try:
        messages = _render_messages(prompt_version, case.inputs)
    except ValueError as exc:
        return _error_result(
            run_id=run_id,
            case=case,
            prompt_version=prompt_version,
            variant=variant,
            model_name=model_name,
            error_type=str(exc),
        ), False
    except (TypeError, KeyError):
        return _error_result(
            run_id=run_id,
            case=case,
            prompt_version=prompt_version,
            variant=variant,
            model_name=model_name,
            error_type="invalid_prompt_variables",
        ), False

    raw_payload = {
        "model": model_name,
        "messages": messages,
        "temperature": 0,
        "max_tokens": max_tokens,
    }
    if request_has_blocked_topic(raw_payload, policy):
        return _error_result(
            run_id=run_id,
            case=case,
            prompt_version=prompt_version,
            variant=variant,
            model_name=model_name,
            error_type="blocked_input",
        ), False
    payload = sanitize_request_payload(raw_payload, policy)

    reservation = None
    try:
        reservation = reserve_budget(
            db,
            api_key,
            payload,
            eval_service.provider_names,
            request_id=str(uuid.uuid4()),
        )
    except BudgetExceeded:
        return _error_result(
            run_id=run_id,
            case=case,
            prompt_version=prompt_version,
            variant=variant,
            model_name=model_name,
            error_type="budget_exceeded",
            duration_ms=(time.perf_counter() - started) * 1000,
        ), True
    except PricingNotConfigured:
        return _error_result(
            run_id=run_id,
            case=case,
            prompt_version=prompt_version,
            variant=variant,
            model_name=model_name,
            error_type="pricing_not_configured",
            duration_ms=(time.perf_counter() - started) * 1000,
        ), False
    except InvalidBudgetRequest:
        return _error_result(
            run_id=run_id,
            case=case,
            prompt_version=prompt_version,
            variant=variant,
            model_name=model_name,
            error_type="invalid_budget_request",
            duration_ms=(time.perf_counter() - started) * 1000,
        ), False
    except Exception:
        db.rollback()
        logger.exception("Could not reserve budget for evaluation call.")
        return _error_result(
            run_id=run_id,
            case=case,
            prompt_version=prompt_version,
            variant=variant,
            model_name=model_name,
            error_type="budget_reservation_error",
            duration_ms=(time.perf_counter() - started) * 1000,
        ), True

    totals: dict[str, Any] = {
        "provider_name": None,
        "prompt_tokens": 0,
        "completion_tokens": 0,
        "cost_inr": Decimal("0"),
    }
    try:
        response_body = eval_service.complete(
            payload,
            on_usage=_on_eval_usage(reservation.request_id, totals),
        )
    except ProviderUnavailable:
        release_reservation(db, reservation.request_id)
        return _error_result(
            run_id=run_id,
            case=case,
            prompt_version=prompt_version,
            variant=variant,
            model_name=model_name,
            error_type="provider_unavailable",
            duration_ms=(time.perf_counter() - started) * 1000,
        ), False
    except UpstreamHTTPError as exc:
        release_reservation(db, reservation.request_id)
        return _error_result(
            run_id=run_id,
            case=case,
            prompt_version=prompt_version,
            variant=variant,
            model_name=model_name,
            error_type=f"upstream_http_{exc.status_code}",
            duration_ms=(time.perf_counter() - started) * 1000,
        ), False
    except UsageAccountingError:
        # Leave an unsettled reservation in place for reconciliation; never
        # report a successful eval when provider usage could not be recorded.
        return _error_result(
            run_id=run_id,
            case=case,
            prompt_version=prompt_version,
            variant=variant,
            model_name=model_name,
            error_type="usage_accounting_error",
            duration_ms=(time.perf_counter() - started) * 1000,
        ), False
    except Exception:
        release_reservation(db, reservation.request_id)
        logger.exception("Unexpected evaluation failure; response content omitted.")
        return _error_result(
            run_id=run_id,
            case=case,
            prompt_version=prompt_version,
            variant=variant,
            model_name=model_name,
            error_type="evaluation_error",
            duration_ms=(time.perf_counter() - started) * 1000,
        ), False

    if not isinstance(response_body, dict):
        return _error_result(
            run_id=run_id,
            case=case,
            prompt_version=prompt_version,
            variant=variant,
            model_name=model_name,
            error_type="invalid_response",
            duration_ms=(time.perf_counter() - started) * 1000,
            provider_name=totals["provider_name"],
            prompt_tokens=totals["prompt_tokens"],
            completion_tokens=totals["completion_tokens"],
            cost_inr=totals["cost_inr"],
        ), False
    safe_response = redact_response(response_body, policy)
    if response_has_blocked_topic(safe_response, policy):
        return _error_result(
            run_id=run_id,
            case=case,
            prompt_version=prompt_version,
            variant=variant,
            model_name=model_name,
            error_type="blocked_output",
            duration_ms=(time.perf_counter() - started) * 1000,
            provider_name=totals["provider_name"],
            prompt_tokens=totals["prompt_tokens"],
            completion_tokens=totals["completion_tokens"],
            cost_inr=totals["cost_inr"],
        ), False
    output_text = _extract_output_text(safe_response)
    if output_text is None:
        return _error_result(
            run_id=run_id,
            case=case,
            prompt_version=prompt_version,
            variant=variant,
            model_name=model_name,
            error_type="empty_output",
            duration_ms=(time.perf_counter() - started) * 1000,
            provider_name=totals["provider_name"],
            prompt_tokens=totals["prompt_tokens"],
            completion_tokens=totals["completion_tokens"],
            cost_inr=totals["cost_inr"],
        ), False
    result = EvaluationResult(
        run_id=run_id,
        case_id=case.id,
        prompt_version_id=prompt_version.id,
        variant=variant,
        model_name=model_name,
        provider_name=totals["provider_name"],
        output_text=output_text,
        exact_match=_exact_match(output_text, case.expected_output),
        duration_ms=(time.perf_counter() - started) * 1000,
        prompt_tokens=totals["prompt_tokens"],
        completion_tokens=totals["completion_tokens"],
        cost_inr=totals["cost_inr"],
    )
    return result, False


def _result_json(result: EvaluationResult) -> dict[str, Any]:
    return {
        "case_id": result.case_id,
        "prompt_version_id": result.prompt_version_id,
        "variant": result.variant,
        "model": result.model_name,
        "provider": result.provider_name,
        "output": result.output_text,
        "exact_match": result.exact_match,
        "duration_ms": result.duration_ms,
        "prompt_tokens": result.prompt_tokens,
        "completion_tokens": result.completion_tokens,
        "cost_inr": str(result.cost_inr),
        "error_type": result.error_type,
    }


def _build_summary(results: list[EvaluationResult]) -> list[dict[str, Any]]:
    buckets: dict[tuple[str, str], list[EvaluationResult]] = {}
    for result in results:
        buckets.setdefault((result.variant, result.model_name), []).append(result)
    summary = []
    for (variant, model), items in sorted(buckets.items()):
        comparable = [item for item in items if item.exact_match is not None]
        matches = sum(item.exact_match is True for item in comparable)
        summary.append(
            {
                "variant": variant,
                "model": model,
                "cases": len(items),
                "evaluated": len(comparable),
                "exact_matches": matches,
                "exact_match_rate": matches / len(comparable) if comparable else None,
                "average_latency_ms": (
                    sum(item.duration_ms or 0 for item in items) / len(items)
                    if items
                    else None
                ),
                "total_cost_inr": str(sum((Decimal(str(item.cost_inr)) for item in items), Decimal("0"))),
                "prompt_tokens": sum(item.prompt_tokens for item in items),
                "completion_tokens": sum(item.completion_tokens for item in items),
                "errors": sum(item.error_type is not None for item in items),
            }
        )
    return summary


def _execute_evaluation_run(
    db: Session,
    *,
    run: EvaluationRun,
    api_key: ApiKey,
    dataset: EvaluationDataset,
    version_a: PromptVersion,
    version_b: PromptVersion,
    cases: list[EvaluationCase],
    models: list[str],
    max_tokens: int,
) -> None:
    policy = _policy_for_team(db, run.team_id)
    had_errors = False
    budget_exhausted = False
    for case in cases:
        for model_name in models:
            for variant, prompt_version in (("A", version_a), ("B", version_b)):
                result, stop_for_budget = _run_one_evaluation(
                    db=db,
                    api_key=api_key,
                    run_id=run.id,
                    case=case,
                    prompt_version=prompt_version,
                    variant=variant,
                    model_name=model_name,
                    max_tokens=max_tokens,
                    policy=policy,
                )
                db.add(result)
                had_errors = had_errors or result.error_type is not None
                db.commit()
                if stop_for_budget:
                    budget_exhausted = True
                    break
            if budget_exhausted:
                break
        if budget_exhausted:
            break
    results = (
        db.query(EvaluationResult)
        .filter(EvaluationResult.run_id == run.id)
        .order_by(EvaluationResult.id)
        .all()
    )
    run.status = "partial" if had_errors or budget_exhausted else "completed"
    run.summary = _build_summary(results)
    run.completed_at = datetime.now(timezone.utc)
    db.commit()


def _run_evaluation_background(run_id: str) -> None:
    """Best-effort process-local worker; results remain pollable in Postgres."""
    db = SessionLocal()
    try:
        run = db.query(EvaluationRun).filter(EvaluationRun.id == run_id).one_or_none()
        if run is None or run.status != "queued":
            return
        options = run.summary if isinstance(run.summary, dict) else {}
        api_key = (
            db.query(ApiKey)
            .filter(ApiKey.id == run.created_by_api_key_id, ApiKey.team_id == run.team_id)
            .one_or_none()
        )
        dataset = db.query(EvaluationDataset).filter(EvaluationDataset.id == run.dataset_id).one_or_none()
        version_a = db.query(PromptVersion).filter(PromptVersion.id == run.prompt_a_version_id).one_or_none()
        version_b = db.query(PromptVersion).filter(PromptVersion.id == run.prompt_b_version_id).one_or_none()
        if (
            api_key is None
            or not api_key.is_active
            or dataset is None
            or version_a is None
            or version_b is None
        ):
            run.status = "failed"
            run.summary = {"error": "evaluation_inputs_unavailable"}
            run.completed_at = datetime.now(timezone.utc)
            db.commit()
            return
        cases = (
            db.query(EvaluationCase)
            .filter(EvaluationCase.dataset_id == dataset.id)
            .order_by(EvaluationCase.id)
            .limit(int(options.get("max_cases", 5)))
            .all()
        )
        run.status = "running"
        db.commit()
        _execute_evaluation_run(
            db,
            run=run,
            api_key=api_key,
            dataset=dataset,
            version_a=version_a,
            version_b=version_b,
            cases=cases,
            models=list(run.model_names),
            max_tokens=int(options.get("max_tokens", 256)),
        )
    except Exception:
        db.rollback()
        logger.exception("Background evaluation %s failed.", run_id)
        try:
            run = db.query(EvaluationRun).filter(EvaluationRun.id == run_id).one_or_none()
            if run is not None:
                run.status = "failed"
                run.summary = {"error": "evaluation_worker_error"}
                run.completed_at = datetime.now(timezone.utc)
                db.commit()
        except Exception:
            db.rollback()
    finally:
        db.close()


@router.post("/v1/prompts", status_code=status.HTTP_201_CREATED)
def create_prompt(
    body: PromptCreate,
    response: Response,
    api_key: ApiKey = Depends(enforce_rate_limit),
    db: Session = Depends(get_db),
):
    policy = _policy_for_team(db, api_key.team_id)
    if redact_value(body.name, policy) != body.name:
        raise HTTPException(status_code=422, detail="Prompt name cannot contain PII.")
    safe_messages = sanitize_request_payload({"messages": body.messages}, policy)["messages"]
    prompt = RegisteredPrompt(
        team_id=api_key.team_id,
        name=body.name,
        description=redact_value(body.description, policy),
        active_version=1,
    )
    db.add(prompt)
    try:
        db.flush()
        version = PromptVersion(
            prompt_id=prompt.id,
            version=1,
            messages_template=safe_messages,
            input_variables=_variables(safe_messages),
            change_note=redact_value(body.change_note, policy),
            created_by_api_key_id=api_key.id,
        )
        db.add(version)
        db.commit()
        db.refresh(prompt)
    except IntegrityError as exc:
        db.rollback()
        raise HTTPException(status_code=409, detail="Prompt name already exists for this team.") from exc
    response.headers["Location"] = f"/v1/prompts/{prompt.name}"
    return _prompt_json(prompt, version)


@router.get("/v1/prompts")
def list_prompts(
    api_key: ApiKey = Depends(enforce_rate_limit),
    db: Session = Depends(get_db),
):
    prompts = (
        db.query(RegisteredPrompt)
        .filter(RegisteredPrompt.team_id == api_key.team_id)
        .order_by(RegisteredPrompt.name)
        .all()
    )
    return {"data": [_prompt_json(prompt) for prompt in prompts]}


@router.get("/v1/prompts/{prompt_name}")
def get_prompt(
    prompt_name: str,
    api_key: ApiKey = Depends(enforce_rate_limit),
    db: Session = Depends(get_db),
):
    prompt = (
        db.query(RegisteredPrompt)
        .filter(
            RegisteredPrompt.team_id == api_key.team_id,
            RegisteredPrompt.name == _require_name(prompt_name),
        )
        .one_or_none()
    )
    if prompt is None:
        raise HTTPException(status_code=404, detail="Prompt was not found.")
    active = None
    if prompt.active_version is not None:
        active = (
            db.query(PromptVersion)
            .filter(
                PromptVersion.prompt_id == prompt.id,
                PromptVersion.version == prompt.active_version,
            )
            .one_or_none()
        )
    return _prompt_json(prompt, active)


@router.get("/v1/prompts/{prompt_name}/versions")
def list_prompt_versions(
    prompt_name: str,
    api_key: ApiKey = Depends(enforce_rate_limit),
    db: Session = Depends(get_db),
):
    prompt = (
        db.query(RegisteredPrompt)
        .filter(
            RegisteredPrompt.team_id == api_key.team_id,
            RegisteredPrompt.name == _require_name(prompt_name),
        )
        .one_or_none()
    )
    if prompt is None:
        raise HTTPException(status_code=404, detail="Prompt was not found.")
    versions = (
        db.query(PromptVersion)
        .filter(PromptVersion.prompt_id == prompt.id)
        .order_by(PromptVersion.version)
        .all()
    )
    return {"data": [_version_json(version, prompt.active_version) for version in versions]}


@router.post("/v1/prompts/{prompt_name}/versions", status_code=status.HTTP_201_CREATED)
def create_prompt_version(
    prompt_name: str,
    body: PromptVersionCreate,
    api_key: ApiKey = Depends(enforce_rate_limit),
    db: Session = Depends(get_db),
):
    prompt = (
        db.query(RegisteredPrompt)
        .filter(
            RegisteredPrompt.team_id == api_key.team_id,
            RegisteredPrompt.name == _require_name(prompt_name),
        )
        .one_or_none()
    )
    if prompt is None:
        raise HTTPException(status_code=404, detail="Prompt was not found.")
    policy = _policy_for_team(db, api_key.team_id)
    safe_messages = sanitize_request_payload({"messages": body.messages}, policy)["messages"]
    latest = (
        db.query(PromptVersion.version)
        .filter(PromptVersion.prompt_id == prompt.id)
        .order_by(PromptVersion.version.desc())
        .first()
    )
    version_number = (latest[0] if latest else 0) + 1
    version = PromptVersion(
        prompt_id=prompt.id,
        version=version_number,
        messages_template=safe_messages,
        input_variables=_variables(safe_messages),
        change_note=redact_value(body.change_note, policy),
        created_by_api_key_id=api_key.id,
    )
    db.add(version)
    if body.activate:
        prompt.active_version = version_number
        prompt.updated_at = datetime.now(timezone.utc)
    try:
        db.commit()
    except IntegrityError as exc:
        db.rollback()
        raise HTTPException(
            status_code=409,
            detail="Prompt version changed concurrently; retry the request.",
        ) from exc
    db.refresh(version)
    return _version_json(version, prompt.active_version)


@router.post("/v1/prompts/{prompt_name}/activate/{version}")
def activate_prompt_version(
    prompt_name: str,
    version: int,
    api_key: ApiKey = Depends(enforce_rate_limit),
    db: Session = Depends(get_db),
):
    prompt = (
        db.query(RegisteredPrompt)
        .filter(
            RegisteredPrompt.team_id == api_key.team_id,
            RegisteredPrompt.name == _require_name(prompt_name),
        )
        .one_or_none()
    )
    if prompt is None:
        raise HTTPException(status_code=404, detail="Prompt was not found.")
    exists = (
        db.query(PromptVersion.id)
        .filter(PromptVersion.prompt_id == prompt.id, PromptVersion.version == version)
        .first()
    )
    if exists is None:
        raise HTTPException(status_code=404, detail="Prompt version was not found.")
    prompt.active_version = version
    prompt.updated_at = datetime.now(timezone.utc)
    db.commit()
    return {"name": prompt.name, "active_version": version}


@router.post("/v1/eval-datasets", status_code=status.HTTP_201_CREATED)
def create_dataset(
    body: DatasetCreate,
    response: Response,
    api_key: ApiKey = Depends(enforce_rate_limit),
    db: Session = Depends(get_db),
):
    policy = _policy_for_team(db, api_key.team_id)
    if redact_value(body.name, policy) != body.name:
        raise HTTPException(status_code=422, detail="Dataset name cannot contain PII.")
    dataset = EvaluationDataset(
        team_id=api_key.team_id,
        name=body.name,
        description=redact_value(body.description, policy),
        created_by_api_key_id=api_key.id,
    )
    db.add(dataset)
    try:
        db.flush()
        for case in body.cases:
            db.add(
                EvaluationCase(
                    dataset_id=dataset.id,
                    case_key=redact_value(case.case_key, policy),
                    inputs=redact_value(case.inputs, policy),
                    expected_output=redact_value(case.expected_output, policy),
                )
            )
        db.commit()
        db.refresh(dataset)
    except IntegrityError as exc:
        db.rollback()
        raise HTTPException(
            status_code=409,
            detail="Dataset name or redacted case key already exists for this team.",
        ) from exc
    response.headers["Location"] = f"/v1/eval-datasets/{dataset.name}"
    return _dataset_json(dataset, db.query(EvaluationCase).filter(EvaluationCase.dataset_id == dataset.id).count())


@router.get("/v1/eval-datasets")
def list_datasets(
    api_key: ApiKey = Depends(enforce_rate_limit),
    db: Session = Depends(get_db),
):
    datasets = (
        db.query(EvaluationDataset)
        .filter(EvaluationDataset.team_id == api_key.team_id)
        .order_by(EvaluationDataset.name)
        .all()
    )
    return {
        "data": [
            _dataset_json(
                dataset,
                db.query(EvaluationCase).filter(EvaluationCase.dataset_id == dataset.id).count(),
            )
            for dataset in datasets
        ]
    }


@router.get("/v1/eval-datasets/{dataset_name}")
def get_dataset(
    dataset_name: str,
    api_key: ApiKey = Depends(enforce_rate_limit),
    db: Session = Depends(get_db),
):
    dataset = (
        db.query(EvaluationDataset)
        .filter(
            EvaluationDataset.team_id == api_key.team_id,
            EvaluationDataset.name == _require_name(dataset_name),
        )
        .one_or_none()
    )
    if dataset is None:
        raise HTTPException(status_code=404, detail="Evaluation dataset was not found.")
    cases = (
        db.query(EvaluationCase)
        .filter(EvaluationCase.dataset_id == dataset.id)
        .order_by(EvaluationCase.id)
        .all()
    )
    result = _dataset_json(dataset, len(cases))
    result["cases"] = [
        {
            "case_key": case.case_key,
            "inputs": case.inputs,
            "expected_output": case.expected_output,
        }
        for case in cases
    ]
    return result


@router.post("/v1/evals/run", status_code=status.HTTP_201_CREATED)
def run_evaluation(
    body: EvaluationRunInput,
    api_key: ApiKey = Depends(enforce_rate_limit),
    db: Session = Depends(get_db),
    background_tasks: BackgroundTasks = None,
    background: bool = False,
):
    dataset_name = _require_name(body.dataset)
    dataset = (
        db.query(EvaluationDataset)
        .filter(
            EvaluationDataset.team_id == api_key.team_id,
            EvaluationDataset.name == dataset_name,
        )
        .one_or_none()
    )
    if dataset is None:
        raise HTTPException(status_code=404, detail="Evaluation dataset was not found.")
    prompt_a, version_a = _resolve_prompt_version(db, api_key.team_id, body.prompt_a)
    prompt_b, version_b = _resolve_prompt_version(db, api_key.team_id, body.prompt_b)
    if version_a.id == version_b.id:
        raise HTTPException(status_code=400, detail="Choose two different prompt versions to compare.")
    cases = (
        db.query(EvaluationCase)
        .filter(EvaluationCase.dataset_id == dataset.id)
        .order_by(EvaluationCase.id)
        .limit(body.max_cases)
        .all()
    )
    if not cases:
        raise HTTPException(status_code=400, detail="Evaluation dataset has no cases.")
    if len(cases) * len(body.models) * 2 > 20:
        raise HTTPException(
            status_code=400,
            detail="A run is limited to 20 completion calls; reduce max_cases or models.",
        )
    run_id = str(uuid.uuid4())
    run = EvaluationRun(
        id=run_id,
        team_id=api_key.team_id,
        dataset_id=dataset.id,
        prompt_a_version_id=version_a.id,
        prompt_b_version_id=version_b.id,
        model_names=body.models,
        status="queued" if background else "running",
        summary=(
            {"max_cases": body.max_cases, "max_tokens": body.max_tokens}
            if background
            else None
        ),
        created_by_api_key_id=api_key.id,
    )
    db.add(run)
    db.commit()

    if background:
        if background_tasks is None:
            run.status = "failed"
            run.summary = {"error": "background_tasks_unavailable"}
            run.completed_at = datetime.now(timezone.utc)
            db.commit()
            raise HTTPException(status_code=503, detail="Background evaluation is unavailable.")
        background_tasks.add_task(_run_evaluation_background, run_id)
        return JSONResponse(
            status_code=status.HTTP_202_ACCEPTED,
            content={
                "run_id": run_id,
                "status": "queued",
                "dataset": dataset.name,
                "prompt_a": {"name": prompt_a.name, "version": version_a.version},
                "prompt_b": {"name": prompt_b.name, "version": version_b.version},
                "models": body.models,
                "poll": f"/v1/evals/{run_id}",
            },
        )

    _execute_evaluation_run(
        db,
        run=run,
        api_key=api_key,
        dataset=dataset,
        version_a=version_a,
        version_b=version_b,
        cases=cases,
        models=body.models,
        max_tokens=body.max_tokens,
    )
    results = (
        db.query(EvaluationResult)
        .filter(EvaluationResult.run_id == run_id)
        .order_by(EvaluationResult.id)
        .all()
    )
    return {
        "run_id": run_id,
        "status": run.status,
        "dataset": dataset.name,
        "prompt_a": {"name": prompt_a.name, "version": version_a.version},
        "prompt_b": {"name": prompt_b.name, "version": version_b.version},
        "models": body.models,
        "summary": run.summary,
        "results": [_result_json(result) for result in results],
    }


@router.get("/v1/evals/{run_id}")
def get_evaluation(
    run_id: str,
    api_key: ApiKey = Depends(enforce_rate_limit),
    db: Session = Depends(get_db),
):
    run = (
        db.query(EvaluationRun)
        .filter(EvaluationRun.id == run_id, EvaluationRun.team_id == api_key.team_id)
        .one_or_none()
    )
    if run is None:
        raise HTTPException(status_code=404, detail="Evaluation run was not found.")
    results = (
        db.query(EvaluationResult)
        .filter(EvaluationResult.run_id == run.id)
        .order_by(EvaluationResult.id)
        .all()
    )
    return {
        "run_id": run.id,
        "status": run.status,
        "models": run.model_names,
        "summary": run.summary,
        "created_at": run.created_at,
        "completed_at": run.completed_at,
        "results": [_result_json(result) for result in results],
    }


def _version_json(version: PromptVersion, active_version: int | None = None) -> dict[str, Any]:
    return {
        "version": version.version,
        "messages": version.messages_template,
        "input_variables": version.input_variables,
        "change_note": version.change_note,
        "active": version.version == active_version,
        "created_at": version.created_at,
    }


def _prompt_json(
    prompt: RegisteredPrompt,
    active: PromptVersion | None = None,
) -> dict[str, Any]:
    return {
        "name": prompt.name,
        "description": prompt.description,
        "active_version": prompt.active_version,
        "created_at": prompt.created_at,
        "updated_at": prompt.updated_at,
        "active": _version_json(active, prompt.active_version) if active is not None else None,
    }


def _dataset_json(dataset: EvaluationDataset, case_count: int) -> dict[str, Any]:
    return {
        "name": dataset.name,
        "description": dataset.description,
        "case_count": case_count,
        "created_at": dataset.created_at,
    }
