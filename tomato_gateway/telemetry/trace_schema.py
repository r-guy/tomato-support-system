from datetime import datetime
from decimal import Decimal

from pydantic import BaseModel, ConfigDict, Field


class TraceEvent(BaseModel):
    model_config = ConfigDict(extra="forbid")

    event_id: str
    trace_id: str
    event_type: str = "gateway.http_request"
    http_method: str
    route: str
    status_code: int = Field(ge=100, le=599)
    started_at: datetime
    finished_at: datetime
    duration_ms: float = Field(ge=0)
    team_id: int | None = None
    api_key_id: int | None = None
    provider_name: str | None = None
    model_name: str | None = None
    stream: bool = False
    prompt_tokens: int | None = Field(default=None, ge=0)
    completion_tokens: int | None = Field(default=None, ge=0)
    total_tokens: int | None = Field(default=None, ge=0)
    cost_inr: Decimal | None = Field(default=None, ge=0)
    usage_source: str | None = None
    error_type: str | None = None
    cache_hit: bool = False
    cache_layer: str | None = None
    cache_similarity: float | None = Field(default=None, ge=0, le=1)
