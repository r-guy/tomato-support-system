"""Kafka-to-Postgres trace processor.

Run with ``python -m tomato_gateway.telemetry.trace_consumer``.
"""

import json
import logging
import os

from ..core.database import SessionLocal
from .traces import kafka_options
from .trace_store import store_trace_event

logging.basicConfig(level=os.getenv("LOG_LEVEL", "INFO"))
logger = logging.getLogger(__name__)


def main() -> None:
    bootstrap_servers = [
        server.strip()
        for server in os.getenv("KAFKA_BOOTSTRAP_SERVERS", "").split(",")
        if server.strip()
    ]
    if not bootstrap_servers:
        raise RuntimeError("Set KAFKA_BOOTSTRAP_SERVERS before starting the trace consumer.")

    from kafka import KafkaConsumer

    consumer = KafkaConsumer(
        os.getenv("TOMATO_TRACE_TOPIC", "tomato-traces"),
        bootstrap_servers=bootstrap_servers,
        group_id=os.getenv("TOMATO_TRACE_CONSUMER_GROUP", "tomato-trace-writer"),
        enable_auto_commit=False,
        auto_offset_reset=os.getenv("TOMATO_TRACE_OFFSET_RESET", "earliest"),
        value_deserializer=lambda raw: json.loads(raw.decode("utf-8")),
        **kafka_options(),
    )
    logger.info("Consuming trace events from topic %s", os.getenv("TOMATO_TRACE_TOPIC", "tomato-traces"))

    try:
        for message in consumer:
            db = SessionLocal()
            try:
                inserted = store_trace_event(db, message.value)
                consumer.commit()
                if inserted:
                    logger.debug("Stored trace event %s", message.value.get("event_id"))
            except Exception:
                db.rollback()
                logger.exception("Trace persistence failed; Kafka offset was not committed.")
                raise
            finally:
                db.close()
    finally:
        consumer.close()


if __name__ == "__main__":
    main()
