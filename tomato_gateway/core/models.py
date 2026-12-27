from typing import Any

from pydantic import BaseModel, ConfigDict, Field


class ChatCompletionRequest(BaseModel):
    """OpenAI-compatible chat-completion request.

    Unknown fields are retained so provider-specific OpenAI-compatible options
    (such as response_format or tool_choice) can pass through the gateway.
    """

    model_config = ConfigDict(extra="allow")

    model: str
    messages: list[dict[str, Any]]
    stream: bool = False
    temperature: float | None = None
    max_tokens: int | None = None
    tools: list[dict[str, Any]] | None = None


class ErrorResponse(BaseModel):
    error: str
    message: str


def request_payload(request: ChatCompletionRequest) -> dict[str, Any]:
    """Return all explicitly supplied OpenAI/provider fields."""
    return request.model_dump(exclude_none=True)
