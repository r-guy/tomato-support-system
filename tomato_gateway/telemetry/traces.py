import json
import logging
import os
import queue
import threading
import uuid
from datetime import datetime, timezone
from typing import Any

logger = logging.getLogger(__name__)


def kafka_options() -> dict[str, Any]:
    options: dict[str, Any] = {
        "security_protocol": os.getenv("KAFKA_SECURITY_PROTOCOL", "PLAINTEXT"),
    }
    mechanism = os.getenv("KAFKA_SASL_MECHANISM")
    username = os.getenv("KAFKA_SASL_USERNAME")
    password = os.getenv("KAFKA_SASL_PASSWORD")
    if mechanism:
        options["sasl_mechanism"] = mechanism
    if username:
        options["sasl_plain_username"] = username
    if password:
        options["sasl_plain_password"] = password
    cafile = os.getenv("KAFKA_SSL_CAFILE")
    if cafile:
        options["ssl_cafile"] = cafile
    return options


def new_trace_event(
    *,
    trace_id: str,
    http_method: str,
    route: str,
    status_code: int,
    started_at: datetime,
    finished_at: datetime,
    duration_ms: float,
    trace_attributes: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Build the privacy-minimized structured request trace event."""
    attrs = trace_attributes or {}
    return {
        "event_id": str(uuid.uuid4()),
        "trace_id": trace_id,
        "event_type": "gateway.http_request",
        "http_method": http_method,
        "route": route,
        "status_code": status_code,
        "started_at": started_at.astimezone(timezone.utc).isoformat(),
        "finished_at": finished_at.astimezone(timezone.utc).isoformat(),
        "duration_ms": max(0.0, float(duration_ms)),
        "team_id": attrs.get("team_id"),
        "api_key_id": attrs.get("api_key_id"),
        "provider_name": attrs.get("provider_name"),
        "model_name": attrs.get("model_name"),
        "stream": bool(attrs.get("stream", False)),
        "prompt_tokens": attrs.get("prompt_tokens"),
        "completion_tokens": attrs.get("completion_tokens"),
        "total_tokens": attrs.get("total_tokens"),
        "cost_inr": str(attrs["cost_inr"]) if attrs.get("cost_inr") is not None else None,
        "usage_source": attrs.get("usage_source"),
        "error_type": attrs.get("error_type"),
        "cache_hit": bool(attrs.get("cache_hit", False)),
        "cache_layer": attrs.get("cache_layer"),
        "cache_similarity": attrs.get("cache_similarity"),
    }


class TracePublisher:
    """Bounded, asynchronous Kafka publisher; request handlers only enqueue."""

    def __init__(
        self,
        bootstrap_servers: list[str] | None = None,
        topic: str = "tomato-traces",
        queue_size: int = 5000,
    ):
        self.bootstrap_servers = bootstrap_servers or []
        self.topic = topic
        self._queue: queue.Queue[dict[str, Any]] = queue.Queue(maxsize=queue_size)
        self._stop = threading.Event()
        self._worker: threading.Thread | None = None

    @classmethod
    def from_env(cls) -> "TracePublisher":
        servers = [
            server.strip()
            for server in os.getenv("KAFKA_BOOTSTRAP_SERVERS", "").split(",")
            if server.strip()
        ]
        return cls(
            bootstrap_servers=servers,
            topic=os.getenv("TOMATO_TRACE_TOPIC", "tomato-traces"),
            queue_size=max(1, int(os.getenv("TOMATO_TRACE_QUEUE_SIZE", "5000"))),
        )

    @property
    def enabled(self) -> bool:
        return bool(self.bootstrap_servers)

    def start(self) -> None:
        if not self.enabled:
            logger.warning("Kafka tracing is disabled; set KAFKA_BOOTSTRAP_SERVERS to enable it.")
            return
        if self._worker is not None and self._worker.is_alive():
            return
        self._stop.clear()
        self._worker = threading.Thread(
            target=self._run,
            name="tomato-trace-publisher",
            daemon=True,
        )
        self._worker.start()

    def publish(self, event: dict[str, Any]) -> bool:
        if not self.enabled:
            return False
        try:
            self._queue.put_nowait(event)
            return True
        except queue.Full:
            logger.error("Trace queue is full; dropping event_id=%s", event.get("event_id"))
            return False

    def stop(self, timeout: float = 10.0) -> None:
        if self._worker is None:
            return
        self._stop.set()
        self._worker.join(timeout=timeout)
        if self._worker.is_alive():
            logger.warning("Kafka trace publisher did not drain before shutdown timeout.")
        self._worker = None

    def _run(self) -> None:
        producer = None
        try:
            from kafka import KafkaProducer

            while not self._stop.is_set() or not self._queue.empty():
                if producer is None:
                    try:
                        producer = KafkaProducer(
                            bootstrap_servers=self.bootstrap_servers,
                            value_serializer=lambda value: json.dumps(
                                value, separators=(",", ":"), ensure_ascii=False
                            ).encode("utf-8"),
                            acks="all",
                            retries=5,
                            max_block_ms=1000,
                            **kafka_options(),
                        )
                    except Exception:
                        logger.exception("Could not initialize Kafka trace producer; retrying.")
                        self._stop.wait(2.0)
                        continue

                try:
                    event = self._queue.get(timeout=0.25)
                except queue.Empty:
                    continue
                try:
                    future = producer.send(self.topic, value=event)
                    future.add_errback(
                        lambda exc, event_id=event.get("event_id"): logger.error(
                            "Kafka trace publish failed for %s: %s", event_id, exc
                        )
                    )
                except Exception:
                    logger.exception("Kafka trace publish failed for event_id=%s", event.get("event_id"))
                finally:
                    self._queue.task_done()

            if producer is not None:
                producer.flush(timeout=5.0)
        except Exception:
            logger.exception("Kafka trace publisher stopped unexpectedly.")
        finally:
            if producer is not None:
                producer.close(timeout=5.0)
