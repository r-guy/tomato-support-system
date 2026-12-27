import hashlib
import os
from datetime import datetime, timedelta, timezone

from fastapi import Depends, Header, HTTPException, Request
from sqlalchemy.dialects.postgresql import insert as postgres_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.orm import Session

from ..core.database import get_db
from ..core.models_db import ApiKey, RateLimitBucket
from ..storage.repositories_db import ControlPlaneRepository


def _extract_raw_api_key(authorization: str | None, x_api_key: str | None) -> str | None:
    if authorization:
        scheme, separator, credentials = authorization.partition(" ")
        if separator and scheme.lower() == "bearer" and credentials.strip():
            return credentials.strip()
        return None
    return x_api_key.strip() if x_api_key and x_api_key.strip() else None


def require_api_key(
    request: Request,
    authorization: str | None = Header(default=None, alias="Authorization"),
    x_api_key: str | None = Header(default=None, alias="X-API-Key"),
    db: Session = Depends(get_db),
) -> ApiKey:
    raw_key = _extract_raw_api_key(authorization, x_api_key)
    if raw_key is None:
        raise HTTPException(
            status_code=401,
            detail="A valid API key is required.",
            headers={"WWW-Authenticate": "Bearer"},
        )
    api_key = ControlPlaneRepository(db).get_active_api_key(raw_key)
    if api_key is None:
        raise HTTPException(
            status_code=401,
            detail="A valid API key is required.",
            headers={"WWW-Authenticate": "Bearer"},
        )
    trace_attributes = getattr(request.state, "tomato_trace_attributes", None)
    if trace_attributes is not None:
        trace_attributes.update(team_id=api_key.team_id, api_key_id=api_key.id)
    return api_key


def effective_rate_limit(api_key: ApiKey, db: Session) -> int:
    if api_key.rate_limit_per_minute is not None:
        return api_key.rate_limit_per_minute
    team_limit = ControlPlaneRepository(db).get_team_rate_limit(api_key.team_id)
    if team_limit is not None:
        return team_limit
    return max(1, int(os.getenv("DEFAULT_RATE_LIMIT_PER_MINUTE", "60")))


def _minute_window(now: datetime) -> datetime:
    utc_now = now.astimezone(timezone.utc).replace(second=0, microsecond=0)
    # Keep timestamps naive UTC for consistent SQLite/Postgres comparison.
    return utc_now.replace(tzinfo=None)


def consume_rate_limit(
    db: Session,
    api_key: ApiKey,
    now: datetime | None = None,
) -> tuple[int, int]:
    """Atomically count one request; returns (count, allowed limit)."""
    now = now or datetime.now(timezone.utc)
    window_start = _minute_window(now)
    limit = effective_rate_limit(api_key, db)
    dialect = db.get_bind().dialect.name
    if dialect == "postgresql":
        insert = postgres_insert
    elif dialect == "sqlite":
        insert = sqlite_insert
    else:
        raise RuntimeError(f"Rate-limit upserts are unsupported for database dialect {dialect}.")

    # Expire only this key's old fixed-window rows.
    db.query(RateLimitBucket).filter(
        RateLimitBucket.api_key_id == api_key.id,
        RateLimitBucket.window_start < window_start,
    ).delete(synchronize_session=False)

    statement = insert(RateLimitBucket).values(
        api_key_id=api_key.id,
        window_start=window_start,
        request_count=1,
    )
    statement = statement.on_conflict_do_update(
        index_elements=[RateLimitBucket.api_key_id, RateLimitBucket.window_start],
        set_={"request_count": RateLimitBucket.request_count + 1},
    )
    db.execute(statement)
    count = (
        db.query(RateLimitBucket.request_count)
        .filter(
            RateLimitBucket.api_key_id == api_key.id,
            RateLimitBucket.window_start == window_start,
        )
        .scalar()
    )
    db.commit()
    return int(count), limit


def check_rate_limit(count: int, limit: int, now: datetime | None = None) -> None:
    if count <= limit:
        return
    now = now or datetime.now(timezone.utc)
    retry_after = 60 - now.second
    raise HTTPException(
        status_code=429,
        detail="Per-key request limit exceeded.",
        headers={"Retry-After": str(retry_after)},
    )


def enforce_rate_limit(
    api_key: ApiKey = Depends(require_api_key),
    db: Session = Depends(get_db),
) -> ApiKey:
    now = datetime.now(timezone.utc)
    count, limit = consume_rate_limit(db, api_key, now=now)
    check_rate_limit(count, limit, now)
    return api_key
