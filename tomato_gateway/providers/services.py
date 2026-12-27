import json
import logging
import threading
import time
from dataclasses import dataclass
from typing import Any, Callable, Iterator

import requests

from ..core.config import GatewayConfig, ProviderConfig
from .resilience import CircuitBreaker, CircuitState

logger = logging.getLogger(__name__)

RETRYABLE_STATUS_CODES = {429}


class ProviderUnavailable(Exception):
    """A provider failed in a way that is eligible for retry/fallback."""


class UpstreamHTTPError(Exception):
    def __init__(self, status_code: int, body: str):
        super().__init__(f"Provider returned HTTP {status_code}")
        self.status_code = status_code
        self.body = body


@dataclass
class StreamResult:
    response: requests.Response
    provider: ProviderConfig
    model: str
    on_usage: Callable[[str, str, dict[str, Any] | None], None] | None = None
    usage_reported: bool = False


class ChatService:
    def __init__(self, config: GatewayConfig | None = None):
        self.config = config or GatewayConfig.from_env()
        self._providers = self.config.providers
        self._breakers = {
            provider.name: CircuitBreaker(
                self.config.circuit_failure_threshold,
                self.config.circuit_recovery_seconds,
            )
            for provider in self._providers
        }
        self._routing_lock = threading.Lock()
        self._next_provider = 0

    @property
    def chaos_enabled(self) -> bool:
        return self.config.chaos_enabled

    @property
    def provider_names(self) -> tuple[str, ...]:
        return tuple(provider.name for provider in self._providers)

    def _provider_order(self) -> list[ProviderConfig]:
        if not self._providers:
            return []
        with self._routing_lock:
            start = self._next_provider
            self._next_provider = (self._next_provider + 1) % len(self._providers)
        return [
            self._providers[(start + offset) % len(self._providers)]
            for offset in range(len(self._providers))
        ]

    @staticmethod
    def _headers(provider: ProviderConfig) -> dict[str, str]:
        headers = {"Content-Type": "application/json", "Accept": "application/json"}
        if provider.api_key:
            headers["Authorization"] = f"Bearer {provider.api_key}"
        return headers

    def _retry_delay(self, attempt: int, response: requests.Response | None) -> float:
        if response is not None:
            retry_after = response.headers.get("Retry-After")
            if retry_after:
                try:
                    return min(30.0, max(0.0, float(retry_after)))
                except ValueError:
                    pass
        return min(30.0, self.config.retry_base_delay * (2**attempt))

    def _post_with_retries(
        self, provider: ProviderConfig, payload: dict[str, Any]
    ) -> requests.Response:
        last_error: Exception | None = None
        for attempt in range(self.config.max_attempts):
            response: requests.Response | None = None
            try:
                response = requests.post(
                    provider.url,
                    json=payload,
                    headers=self._headers(provider),
                    timeout=(self.config.timeout_connect, self.config.timeout_read),
                    stream=bool(payload.get("stream")),
                )
                if response.status_code == 429 or 500 <= response.status_code <= 599:
                    last_error = ProviderUnavailable(
                        f"{provider.name} returned HTTP {response.status_code}"
                    )
                    response.close()
                    if attempt + 1 < self.config.max_attempts:
                        time.sleep(self._retry_delay(attempt, response))
                        continue
                    break
                if response.status_code >= 400:
                    body = response.text[:2000]
                    response.close()
                    raise UpstreamHTTPError(response.status_code, body)
                return response
            except UpstreamHTTPError:
                raise
            except requests.exceptions.RequestException as exc:
                last_error = exc
                if response is not None:
                    response.close()
                if attempt + 1 < self.config.max_attempts:
                    time.sleep(self._retry_delay(attempt, response))
        raise ProviderUnavailable(f"{provider.name} failed after retries") from last_error

    def _usable_providers(self, order: list[ProviderConfig]):
        for provider in order:
            breaker = self._breakers[provider.name]
            if breaker.allow_request():
                yield provider
            else:
                logger.info("Skipping %s because its circuit is %s", provider.name, CircuitState.OPEN.value)

    def _send(
        self, payload: dict[str, Any], chaos: bool
    ) -> tuple[ProviderConfig, requests.Response]:
        order = self._provider_order()
        if not order:
            raise ProviderUnavailable(
                "No providers configured. Set PROVIDER_A_URL/PROVIDER_A_BASE_URL "
                "and/or PROVIDER_B_URL/PROVIDER_B_BASE_URL."
            )

        attempted = False
        for index, provider in enumerate(self._usable_providers(order)):
            attempted = True
            breaker = self._breakers[provider.name]
            try:
                if chaos and index == 0:
                    raise ProviderUnavailable("Synthetic failure requested by chaos hook")
                response = self._post_with_retries(provider, payload)
                return provider, response
            except UpstreamHTTPError:
                # 4xx responses (other than 429) indicate a request/config issue,
                # not provider unavailability; do not silently mask them by fallback.
                breaker.record_success()
                raise
            except ProviderUnavailable as exc:
                breaker.record_failure()
                logger.warning("%s failed; considering fallback: %s", provider.name, exc)
        if not attempted:
            raise ProviderUnavailable("All provider circuits are open.")
        raise ProviderUnavailable("All configured providers failed.")

    def complete(
        self,
        payload: dict[str, Any],
        chaos: bool = False,
        on_usage: Callable[[str, str, dict[str, Any] | None], None] | None = None,
    ) -> Any:
        provider, response = self._send(payload, chaos)
        try:
            result = response.json()
        except (ValueError, requests.exceptions.RequestException) as exc:
            self._breakers[provider.name].record_failure()
            logger.warning("%s returned invalid JSON: %s", provider.name, exc)
            # Invalid JSON means the first provider response wasn't usable. Try
            # the remaining provider once via the standard fallback path.
            order = [candidate for candidate in self._provider_order() if candidate.name != provider.name]
            for fallback in self._usable_providers(order):
                fallback_response: requests.Response | None = None
                try:
                    fallback_response = self._post_with_retries(fallback, payload)
                    result = fallback_response.json()
                    self._breakers[fallback.name].record_success()
                    if on_usage is not None:
                        usage = result.get("usage") if isinstance(result, dict) else None
                        on_usage(fallback.name, str(payload.get("model", "")), usage)
                    return result
                except UpstreamHTTPError:
                    self._breakers[fallback.name].record_success()
                    raise
                except (ProviderUnavailable, ValueError, requests.exceptions.RequestException):
                    self._breakers[fallback.name].record_failure()
                finally:
                    if fallback_response is not None:
                        fallback_response.close()
            raise ProviderUnavailable("Provider returned an invalid response.") from exc
        else:
            self._breakers[provider.name].record_success()
            if on_usage is not None:
                usage = result.get("usage") if isinstance(result, dict) else None
                on_usage(provider.name, str(payload.get("model", "")), usage)
            return result
        finally:
            response.close()

    def open_stream(
        self,
        payload: dict[str, Any],
        chaos: bool = False,
        on_usage: Callable[[str, str, dict[str, Any] | None], None] | None = None,
    ) -> StreamResult:
        provider, response = self._send(payload, chaos)
        # A successfully established stream is a successful half-open probe.
        # Later stream errors are recorded separately by stream_content().
        self._breakers[provider.name].record_success()
        return StreamResult(
            response=response,
            provider=provider,
            model=str(payload.get("model", "")),
            on_usage=on_usage,
        )

    @staticmethod
    def _pop_sse_event(buffer: bytearray) -> bytes | None:
        delimiters = (b"\r\n\r\n", b"\n\n")
        matches = [(buffer.find(delimiter), delimiter) for delimiter in delimiters]
        matches = [(index, delimiter) for index, delimiter in matches if index >= 0]
        if not matches:
            return None
        index, delimiter = min(matches, key=lambda match: match[0])
        event = bytes(buffer[:index])
        del buffer[: index + len(delimiter)]
        return event

    @staticmethod
    def _usage_from_sse_event(event: bytes) -> dict[str, Any] | None:
        data_lines = []
        for line in event.decode("utf-8", errors="replace").splitlines():
            if line.startswith("data:"):
                data_lines.append(line[5:].lstrip())
        if not data_lines:
            return None
        data = "\n".join(data_lines)
        if data == "[DONE]":
            return None
        try:
            body = json.loads(data)
        except ValueError:
            return None
        usage = body.get("usage") if isinstance(body, dict) else None
        return usage if isinstance(usage, dict) else None

    @staticmethod
    def _report_stream_usage(
        result: StreamResult,
        usage: dict[str, Any] | None,
    ) -> None:
        if result.usage_reported:
            return
        # Mark before calling to avoid duplicate settlement if accounting raises.
        result.usage_reported = True
        if result.on_usage is not None:
            result.on_usage(result.provider.name, result.model, usage)

    def stream_content(self, result: StreamResult) -> Iterator[bytes]:
        """Pass through SSE while capturing provider-reported usage, if present."""
        buffer = bytearray()
        try:
            for chunk in result.response.iter_content(chunk_size=8192):
                if chunk:
                    buffer.extend(chunk)
                    while True:
                        event = self._pop_sse_event(buffer)
                        if event is None:
                            break
                        usage = self._usage_from_sse_event(event)
                        if usage is not None:
                            self._report_stream_usage(result, usage)
                    yield chunk
            if buffer:
                usage = self._usage_from_sse_event(bytes(buffer))
                if usage is not None:
                    self._report_stream_usage(result, usage)
            if not result.usage_reported:
                # Providers without stream usage are charged the reserved
                # maximum; the ledger marks that as a conservative estimate.
                self._report_stream_usage(result, None)
            self._breakers[result.provider.name].record_success()
        except requests.exceptions.RequestException as exc:
            self._breakers[result.provider.name].record_failure()
            logger.warning("%s stream failed after response began: %s", result.provider.name, exc)
            if not result.usage_reported:
                try:
                    self._report_stream_usage(result, None)
                except Exception:
                    logger.exception("Could not settle usage for failed stream.")
            event = json.dumps({"error": {"message": "Upstream stream failed."}})
            yield f"data: {event}\n\n".encode("utf-8")
        except Exception:
            logger.exception("Streaming usage accounting failed.")
            event = json.dumps({"error": {"message": "Usage accounting failed."}})
            yield f"data: {event}\n\n".encode("utf-8")
        finally:
            if not result.usage_reported:
                try:
                    self._report_stream_usage(result, None)
                except Exception:
                    logger.exception("Could not settle usage when stream closed.")
            result.response.close()
