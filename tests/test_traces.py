import asyncio
import unittest
from datetime import datetime, timezone
from decimal import Decimal

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from tomato_gateway.core.database import Base
from tomato_gateway.telemetry.trace_middleware import TraceMiddleware
from tomato_gateway.telemetry.trace_schema import TraceEvent
from tomato_gateway.telemetry.trace_store import store_trace_event
from tomato_gateway.telemetry.traces import TracePublisher, new_trace_event


class RecordingPublisher:
    def __init__(self):
        self.events = []

    def publish(self, event):
        self.events.append(event)
        return True


class TraceTests(unittest.TestCase):
    def setUp(self):
        self.engine = create_engine("sqlite:///:memory:")
        Base.metadata.create_all(self.engine)
        self.session = sessionmaker(bind=self.engine, expire_on_commit=False)()

    def tearDown(self):
        self.session.close()
        self.engine.dispose()

    def test_trace_event_is_structured_and_does_not_contain_prompts(self):
        now = datetime.now(timezone.utc)
        event = new_trace_event(
            trace_id="trace-id",
            http_method="POST",
            route="/v1/chat/completions",
            status_code=200,
            started_at=now,
            finished_at=now,
            duration_ms=1.5,
            trace_attributes={
                "team_id": 1,
                "api_key_id": 2,
                "model_name": "model-x",
                "cost_inr": "0.001",
                "request_body": "must-not-be-recorded",
            },
        )

        validated = TraceEvent.model_validate(event)
        self.assertEqual(validated.team_id, 1)
        self.assertEqual(validated.cost_inr, Decimal("0.001"))
        self.assertNotIn("request_body", event)

    def test_asgi_middleware_adds_request_id_and_publishes_completed_request(self):
        publisher = RecordingPublisher()

        async def app(_scope, _receive, send):
            await send({"type": "http.response.start", "status": 201, "headers": []})
            await send({"type": "http.response.body", "body": b"ok", "more_body": False})

        middleware = TraceMiddleware(app, publisher)
        sent = []

        async def send(message):
            sent.append(message)

        async def receive():
            return {"type": "http.request", "body": b"", "more_body": False}

        scope = {
            "type": "http",
            "method": "POST",
            "path": "/v1/chat/completions",
            "headers": [],
            "state": {},
        }
        asyncio.run(middleware(scope, receive, send))

        response_headers = dict(sent[0]["headers"])
        self.assertIn(b"x-request-id", response_headers)
        self.assertEqual(len(publisher.events), 1)
        trace = TraceEvent.model_validate(publisher.events[0])
        self.assertEqual(trace.status_code, 201)
        self.assertEqual(trace.trace_id, response_headers[b"x-request-id"].decode())

    def test_consumer_persistence_is_idempotent(self):
        now = datetime.now(timezone.utc)
        event = new_trace_event(
            trace_id="same-trace",
            http_method="GET",
            route="/health",
            status_code=200,
            started_at=now,
            finished_at=now,
            duration_ms=2,
        )

        self.assertTrue(store_trace_event(self.session, event))
        self.assertFalse(store_trace_event(self.session, event))

    def test_publisher_is_a_noop_without_kafka_configuration(self):
        publisher = TracePublisher()
        self.assertFalse(publisher.enabled)
        self.assertFalse(publisher.publish({"event_id": "unused"}))


if __name__ == "__main__":
    unittest.main()
