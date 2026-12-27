"""Privacy and content-safety controls for chat completion payloads."""

import copy
import json
import re
from dataclasses import dataclass
from typing import Any, Iterator

from jsonschema import FormatChecker
from jsonschema.exceptions import SchemaError
from jsonschema.validators import validator_for


_PII_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    (
        "AADHAAR",
        re.compile(r"(?<!\d)[2-9]\d{3}(?:[\s-]?\d{4}){2}(?!\d)"),
    ),
    (
        "PAN",
        re.compile(r"(?<![A-Z0-9])[A-Z]{5}\d{4}[A-Z](?![A-Z0-9])", re.IGNORECASE),
    ),
    (
        "EMAIL",
        re.compile(
            r"(?<![\w.+-])[A-Z0-9.!#$%&'*+/=?^_`{|}~-]{1,64}"
            r"@[A-Z0-9](?:[A-Z0-9-]{0,61}[A-Z0-9])?"
            r"(?:\.[A-Z]{2,63})+(?![\w-])",
            re.IGNORECASE,
        ),
    ),
    (
        "PHONE",
        re.compile(
            r"(?<!\d)(?:\+?91[\s().-]?)?[6-9]\d(?:[\s().-]?\d){8}(?!\d)"
        ),
    ),
)

# Kept longer than the longest supported identifier so output streaming can
# safely handle PII split across provider delta boundaries.
_STREAM_PII_TAIL = 320
_TOPIC_LIMIT = 160
_SCHEMA_MAX_BYTES = 64 * 1024
_SCHEMA_MAX_NODES = 5000
_SCHEMA_MAX_DEPTH = 32
_SCHEMA_PATTERN_MAX_CHARS = 256
_NESTED_QUANTIFIER = re.compile(r"\([^)]*[+*][^)]*\)[+*{]")


class BlockedTopicError(Exception):
    """Raised internally when configured blocked text is found."""


class UnsafeStreamError(Exception):
    """Raised when an upstream stream cannot be safely parsed."""


@dataclass(frozen=True)
class GuardrailPolicy:
    pii_redaction_enabled: bool = True
    blocked_topics: tuple[str, ...] = ()


def redact_pii(text: str) -> str:
    result = text
    for label, pattern in _PII_PATTERNS:
        result = pattern.sub(f"[REDACTED_{label}]", result)
    return result


def pii_match_spans(text: str) -> Iterator[tuple[int, int]]:
    for _, pattern in _PII_PATTERNS:
        for match in pattern.finditer(text):
            yield match.span()


def _map_strings(value: Any, transform) -> Any:
    if isinstance(value, dict):
        return {key: _map_strings(item, transform) for key, item in value.items()}
    if isinstance(value, list):
        return [_map_strings(item, transform) for item in value]
    if isinstance(value, str):
        return transform(value)
    return value


def sanitize_request_payload(
    payload: dict[str, Any],
    policy: GuardrailPolicy,
) -> dict[str, Any]:
    result = copy.deepcopy(payload)
    if policy.pii_redaction_enabled and isinstance(result.get("messages"), list):
        result["messages"] = _map_strings(result["messages"], redact_pii)
    return result


def redact_response(
    response: dict[str, Any],
    policy: GuardrailPolicy,
) -> dict[str, Any]:
    result = copy.deepcopy(response)
    if policy.pii_redaction_enabled:
        return _map_strings(result, redact_pii)
    return result


def redact_value(value: Any, policy: GuardrailPolicy) -> Any:
    if policy.pii_redaction_enabled:
        return _map_strings(copy.deepcopy(value), redact_pii)
    return copy.deepcopy(value)


def _collect_strings(value: Any) -> Iterator[str]:
    if isinstance(value, str):
        yield value
    elif isinstance(value, dict):
        for child in value.values():
            yield from _collect_strings(child)
    elif isinstance(value, list):
        for child in value:
            yield from _collect_strings(child)


def _normalized_text(value: str) -> str:
    return " ".join(value.split()).casefold()


def request_has_blocked_topic(payload: dict[str, Any], policy: GuardrailPolicy) -> bool:
    messages = payload.get("messages")
    if not isinstance(messages, list) or not policy.blocked_topics:
        return False
    text = _normalized_text("\n".join(_collect_strings(messages)))
    return any(_normalized_text(topic) in text for topic in policy.blocked_topics)


def response_has_blocked_topic(response: dict[str, Any], policy: GuardrailPolicy) -> bool:
    if not policy.blocked_topics:
        return False
    choices = response.get("choices")
    if not isinstance(choices, list):
        return False
    generated: list[str] = []
    for choice in choices:
        if not isinstance(choice, dict):
            continue
        message = choice.get("message")
        if isinstance(message, dict):
            generated.extend(_collect_strings(message))
    text = _normalized_text("\n".join(generated))
    return any(_normalized_text(topic) in text for topic in policy.blocked_topics)


def get_json_schema(payload: dict[str, Any]) -> dict[str, Any] | None:
    response_format = payload.get("response_format")
    if not isinstance(response_format, dict) or response_format.get("type") != "json_schema":
        return None
    definition = response_format.get("json_schema")
    schema = definition.get("schema") if isinstance(definition, dict) else None
    if not isinstance(schema, dict):
        raise ValueError("response_format.json_schema.schema must be a JSON Schema object.")
    if len(json.dumps(schema, separators=(",", ":"), ensure_ascii=False).encode("utf-8")) > _SCHEMA_MAX_BYTES:
        raise ValueError("The supplied JSON Schema exceeds the 64 KiB limit.")
    _check_schema_safety(schema)
    try:
        validator_for(schema).check_schema(schema)
    except SchemaError as exc:
        raise ValueError("The supplied JSON Schema is invalid.") from exc
    return schema


def _check_schema_safety(schema: dict[str, Any]) -> None:
    stack: list[tuple[Any, int]] = [(schema, 0)]
    count = 0
    while stack:
        value, depth = stack.pop()
        count += 1
        if count > _SCHEMA_MAX_NODES or depth > _SCHEMA_MAX_DEPTH:
            raise ValueError("The supplied JSON Schema is too complex.")
        if isinstance(value, dict):
            for key, child in value.items():
                if key in {"$ref", "$dynamicRef"}:
                    if not isinstance(child, str) or not child.startswith("#"):
                        raise ValueError("External JSON Schema references are not allowed.")
                if key == "pattern" and isinstance(child, str):
                    if len(child) > _SCHEMA_PATTERN_MAX_CHARS or _NESTED_QUANTIFIER.search(child):
                        raise ValueError("The JSON Schema contains an unsafe regular expression.")
                stack.append((child, depth + 1))
        elif isinstance(value, list):
            stack.extend((child, depth + 1) for child in value)


def validate_json_response(response: dict[str, Any], schema: dict[str, Any]) -> bool:
    try:
        choices = response.get("choices")
        message = choices[0].get("message") if isinstance(choices, list) and choices else None
        content = message.get("content") if isinstance(message, dict) else None
        if not isinstance(content, str):
            return False
        value = json.loads(content)
        validator_class = validator_for(schema)
        validator_class(schema, format_checker=FormatChecker()).validate(value)
        return True
    except (ValueError, TypeError, IndexError, KeyError):
        return False
    except Exception:
        # A schema or value that jsonschema cannot evaluate is treated as invalid.
        return False


def _event_parts(event: bytes) -> tuple[list[bytes], Any] | None:
    lines = event.replace(b"\r\n", b"\n").split(b"\n")
    data = [line[5:].lstrip() for line in lines if line.startswith(b"data:")]
    if not data:
        return None
    joined = b"\n".join(data)
    if joined == b"[DONE]":
        return lines, "[DONE]"
    try:
        return lines, json.loads(joined.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        raise UnsafeStreamError("Could not safely parse an upstream stream event.")


def _format_sse(body: dict[str, Any], prefix_lines: list[bytes] | None = None) -> bytes:
    lines = [line for line in (prefix_lines or []) if not line.startswith(b"data:")]
    lines.append(
        b"data: "
        + json.dumps(body, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    )
    return b"\n".join(lines) + b"\n\n"


def _set_path(path: tuple[str | int, ...], value: str) -> Any:
    current: Any = value
    for component in reversed(path):
        if isinstance(component, int):
            items = [None] * (component + 1)
            items[component] = current
            current = items
        else:
            current = {component: current}
    return current


class _StreamTextGuard:
    def __init__(self, policy: GuardrailPolicy):
        self.policy = policy
        self.tail_size = max(
            _STREAM_PII_TAIL,
            max((len(topic) + 1 for topic in policy.blocked_topics), default=0),
        )
        self.pending: dict[tuple[int, tuple[str | int, ...]], str] = {}

    def feed(
        self,
        choice_index: int,
        path: tuple[str | int, ...],
        text: str,
        *,
        final: bool = False,
    ) -> str:
        key = (choice_index, path)
        pending = self.pending.get(key, "") + text
        if self.policy.blocked_topics:
            folded = _normalized_text(pending)
            if any(_normalized_text(topic) in folded for topic in self.policy.blocked_topics):
                raise BlockedTopicError

        cut = len(pending) if final else max(0, len(pending) - self.tail_size)
        if not final and cut:
            for start, end in pii_match_spans(pending):
                if start < cut < end:
                    cut = start
        prefix, suffix = pending[:cut], pending[cut:]
        self.pending[key] = suffix
        return redact_pii(prefix) if self.policy.pii_redaction_enabled else prefix

    def flush(self) -> list[tuple[int, tuple[str | int, ...], str]]:
        result = []
        for (choice_index, path), pending in list(self.pending.items()):
            safe_text = self.feed(choice_index, path, "", final=True)
            if safe_text:
                result.append((choice_index, path, safe_text))
        return result


def _walk_delta(
    value: Any,
    choice_index: int,
    guard: _StreamTextGuard,
    path: tuple[str | int, ...] = (),
) -> Any:
    if isinstance(value, dict):
        result = {}
        for key, child in value.items():
            next_path = path + (key,)
            if isinstance(child, str) and key in {"content", "refusal", "arguments", "text"}:
                result[key] = guard.feed(choice_index, next_path, child)
            else:
                result[key] = _walk_delta(child, choice_index, guard, next_path)
        return result
    if isinstance(value, list):
        return [
            _walk_delta(child, choice_index, guard, path + (index,))
            for index, child in enumerate(value)
        ]
    return value


def _pending_chunk(
    choice_index: int,
    path: tuple[str | int, ...],
    text: str,
    base: dict[str, Any] | None = None,
) -> dict[str, Any]:
    result = copy.deepcopy(base or {})
    result.pop("choices", None)
    result.pop("usage", None)
    result["choices"] = [
        {
            "index": choice_index,
            "delta": _set_path(path, text),
            "finish_reason": None,
        }
    ]
    return result


def guard_stream(
    chunks: Iterator[bytes],
    policy: GuardrailPolicy,
) -> Iterator[bytes]:
    """Redact PII and enforce literal blocked-topic phrases across SSE deltas."""
    guard = _StreamTextGuard(policy)
    buffer = bytearray()
    base_body: dict[str, Any] | None = None
    done_seen = False

    def transform_event(event: bytes) -> Iterator[bytes]:
        nonlocal base_body, done_seen
        parsed = _event_parts(event)
        if parsed is None:
            # Comments/keepalives contain no model content and are safe to pass.
            yield event + b"\n\n"
            return
        prefix_lines, body = parsed
        if body == "[DONE]":
            for choice_index, path, text in guard.flush():
                yield _format_sse(_pending_chunk(choice_index, path, text, base_body))
            done_seen = True
            yield b"data: [DONE]\n\n"
            return
        if not isinstance(body, dict):
            raise UnsafeStreamError("Unexpected upstream stream event.")
        if "error" in body:
            if policy.pii_redaction_enabled:
                body = _map_strings(body, redact_pii)
            yield _format_sse(body, prefix_lines)
            return
        if "choices" not in body and "usage" not in body:
            raise UnsafeStreamError("Unexpected upstream stream event.")
        if base_body is None:
            base_body = {key: value for key, value in body.items() if key not in {"choices", "usage"}}
        choices = body.get("choices")
        if isinstance(choices, list):
            for choice in choices:
                if not isinstance(choice, dict):
                    continue
                index = choice.get("index", 0)
                if not isinstance(index, int):
                    index = 0
                if choice.get("finish_reason") is not None:
                    for flushed_index, path, text in guard.flush():
                        yield _format_sse(
                            _pending_chunk(flushed_index, path, text, base_body),
                        )
                delta = choice.get("delta")
                if isinstance(delta, dict):
                    choice["delta"] = _walk_delta(delta, index, guard)
        if policy.pii_redaction_enabled:
            body = _map_strings(body, redact_pii)
        yield _format_sse(body, prefix_lines)

    try:
        for chunk in chunks:
            if not chunk:
                continue
            buffer.extend(chunk)
            while True:
                delimiters = (b"\r\n\r\n", b"\n\n")
                found = [(buffer.find(d), d) for d in delimiters if buffer.find(d) >= 0]
                if not found:
                    break
                index, delimiter = min(found, key=lambda match: match[0])
                event = bytes(buffer[:index])
                del buffer[: index + len(delimiter)]
                try:
                    yield from transform_event(event)
                except BlockedTopicError:
                    yield b'data: {"error":{"message":"Output blocked by team safety policy.","type":"content_policy_violation"}}\n\n'
                    return
                except UnsafeStreamError:
                    yield b'data: {"error":{"message":"Output could not be safely screened.","type":"safety_screening_error"}}\n\n'
                    return
        if buffer:
            try:
                yield from transform_event(bytes(buffer))
            except BlockedTopicError:
                yield b'data: {"error":{"message":"Output blocked by team safety policy.","type":"content_policy_violation"}}\n\n'
                return
            except UnsafeStreamError:
                yield b'data: {"error":{"message":"Output could not be safely screened.","type":"safety_screening_error"}}\n\n'
                return
        if not done_seen:
            try:
                for choice_index, path, text in guard.flush():
                    yield _format_sse(_pending_chunk(choice_index, path, text, base_body))
            except BlockedTopicError:
                yield b'data: {"error":{"message":"Output blocked by team safety policy.","type":"content_policy_violation"}}\n\n'
                return
            yield b"data: [DONE]\n\n"
    finally:
        close = getattr(chunks, "close", None)
        if close is not None:
            close()
