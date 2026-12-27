import time
import uuid
from datetime import datetime, timezone
from typing import Any, Awaitable, Callable

from .traces import TracePublisher, new_trace_event

ASGIMessage = dict[str, Any]
ASGISend = Callable[[ASGIMessage], Awaitable[None]]


class TraceMiddleware:
    """ASGI middleware that records completed HTTP requests, including streams."""

    def __init__(self, app, publisher: TracePublisher):
        self.app = app
        self.publisher = publisher

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        request_id = str(uuid.uuid4())
        state = scope.setdefault("state", {})
        state["tomato_trace_id"] = request_id
        state["tomato_trace_attributes"] = {}
        started_monotonic = time.perf_counter()
        started_at = datetime.now(timezone.utc)
        status_code = 500
        finalized = False

        def finish(error_type: str | None = None) -> None:
            nonlocal finalized
            if finalized:
                return
            finalized = True
            finished_at = datetime.now(timezone.utc)
            route_object = scope.get("route")
            route = getattr(route_object, "path", "<unmatched>")
            attrs = dict(state.get("tomato_trace_attributes") or {})
            if error_type:
                attrs["error_type"] = error_type
            elif status_code >= 500:
                attrs.setdefault("error_type", "gateway_error")
            elif status_code >= 400:
                attrs.setdefault("error_type", "http_error")
            event = new_trace_event(
                trace_id=request_id,
                http_method=scope.get("method", "UNKNOWN"),
                route=route,
                status_code=status_code,
                started_at=started_at,
                finished_at=finished_at,
                duration_ms=(time.perf_counter() - started_monotonic) * 1000,
                trace_attributes=attrs,
            )
            self.publisher.publish(event)

        async def traced_send(message: ASGIMessage) -> None:
            nonlocal status_code
            outgoing = message
            if message["type"] == "http.response.start":
                status_code = int(message["status"])
                outgoing = dict(message)
                headers = list(message.get("headers", []))
                headers.append((b"x-request-id", request_id.encode("ascii")))
                outgoing["headers"] = headers
            await send(outgoing)
            if (
                message["type"] == "http.response.body"
                and not message.get("more_body", False)
            ):
                finish()

        try:
            await self.app(scope, receive, traced_send)
        except Exception as exc:
            finish(type(exc).__name__)
            raise
        finally:
            # Covers disconnects and ASGI apps that do not send a final body.
            finish()
