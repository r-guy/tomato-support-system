"""Read-only dashboard data endpoints for latency and team spend."""

import hmac
import os
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from typing import Any

from fastapi import APIRouter, Depends, Header, HTTPException, Query
from sqlalchemy import and_, func
from sqlalchemy.orm import Session

from ..core.database import get_db
from ..core.models_db import Team, TraceRecord, UsageRecord

router = APIRouter()


def _percentile(values: list[float], percentile: float) -> float | None:
    if not values:
        return None
    ordered = sorted(float(value) for value in values)
    position = (len(ordered) - 1) * percentile
    lower = int(position)
    upper = min(lower + 1, len(ordered) - 1)
    fraction = position - lower
    return ordered[lower] + (ordered[upper] - ordered[lower]) * fraction


def _latency_metrics(db: Session, since: datetime, team_id: int | None):
    query = db.query(TraceRecord.route, TraceRecord.duration_ms).filter(
        TraceRecord.started_at >= since,
        TraceRecord.route == "/v1/chat/completions",
    )
    if team_id is not None:
        query = query.filter(TraceRecord.team_id == team_id)

    by_route: dict[str, list[float]] = defaultdict(list)
    all_durations: list[float] = []
    for route, duration in query.all():
        value = float(duration)
        by_route[route].append(value)
        all_durations.append(value)

    route_rows = []
    for route, durations in sorted(by_route.items()):
        route_rows.append(
            {
                "route": route,
                "samples": len(durations),
                "p50_ms": _percentile(durations, 0.50),
                "p95_ms": _percentile(durations, 0.95),
            }
        )
    return {
        "samples": len(all_durations),
        "p50_ms": _percentile(all_durations, 0.50),
        "p95_ms": _percentile(all_durations, 0.95),
        "by_route": route_rows,
    }


def _spend_by_team(db: Session, since: datetime, team_id: int | None):
    usage_join = and_(
        UsageRecord.team_id == Team.id,
        UsageRecord.created_at >= since,
    )
    query = (
        db.query(
            Team.id,
            Team.name,
            Team.budget_limit,
            Team.current_spend,
            Team.reserved_spend,
            func.count(UsageRecord.request_id),
            func.coalesce(func.sum(UsageRecord.total_cost_inr), 0),
            func.coalesce(func.sum(UsageRecord.prompt_tokens), 0),
            func.coalesce(func.sum(UsageRecord.completion_tokens), 0),
        )
        .outerjoin(UsageRecord, usage_join)
    )
    if team_id is not None:
        query = query.filter(Team.id == team_id)
    query = query.group_by(
        Team.id,
        Team.name,
        Team.budget_limit,
        Team.current_spend,
        Team.reserved_spend,
    ).order_by(Team.id)

    result = []
    for row in query.all():
        result.append(
            {
                "team_id": row[0],
                "team_name": row[1],
                "budget_limit_inr": str(row[2]),
                "current_spend_inr": str(row[3]),
                "reserved_spend_inr": str(row[4]),
                "period_spend_inr": str(Decimal(str(row[6]))),
                "period_requests": int(row[5]),
                "period_prompt_tokens": int(row[7]),
                "period_completion_tokens": int(row[8]),
            }
        )
    return result


def _request_quality_metrics(db: Session, since: datetime, team_id: int | None):
    query = db.query(
        TraceRecord.status_code,
        TraceRecord.error_type,
        TraceRecord.cache_hit,
    ).filter(
        TraceRecord.started_at >= since,
        TraceRecord.route == "/v1/chat/completions",
    )
    if team_id is not None:
        query = query.filter(TraceRecord.team_id == team_id)

    rows = query.all()
    total = len(rows)
    errors = sum(
        status >= 400 or error_type is not None
        for status, error_type, _cache_hit in rows
    )
    cache_hits = sum(bool(cache_hit) for _status, _error, cache_hit in rows)
    return {
        "requests": total,
        "errors": errors,
        "error_rate": errors / total if total else None,
        "cache_hits": cache_hits,
        "cache_hit_rate": cache_hits / total if total else None,
    }


def build_dashboard_summary(
    db: Session,
    *,
    since: datetime,
    team_id: int | None = None,
) -> dict[str, Any]:
    if team_id is not None and db.query(Team.id).filter(Team.id == team_id).first() is None:
        raise HTTPException(status_code=404, detail="Team was not found.")
    now = datetime.now(timezone.utc)
    return {
        "generated_at": now.isoformat(),
        "window": {"since": since.isoformat(), "until": now.isoformat()},
        "team_filter": team_id,
        "latency": _latency_metrics(db, since, team_id),
        "request_quality": _request_quality_metrics(db, since, team_id),
        "spend_by_team": _spend_by_team(db, since, team_id),
    }


@router.get("/v1/admin/observability/summary")
def observability_summary(
    since_hours: int = Query(default=24, ge=1, le=720),
    team_id: int | None = Query(default=None, ge=1),
    x_tomato_admin_token: str | None = Header(default=None, alias="X-Tomato-Admin-Token"),
    db: Session = Depends(get_db),
):
    expected = os.getenv("TOMATO_ADMIN_TOKEN", "")
    if not expected:
        raise HTTPException(
            status_code=503,
            detail="Dashboard access is disabled; configure TOMATO_ADMIN_TOKEN.",
        )
    if not x_tomato_admin_token or not hmac.compare_digest(x_tomato_admin_token, expected):
        raise HTTPException(
            status_code=401,
            detail="A valid dashboard token is required.",
            headers={"WWW-Authenticate": "TomatoAdmin"},
        )
    since = datetime.now(timezone.utc) - timedelta(hours=since_hours)
    return build_dashboard_summary(db, since=since, team_id=team_id)
