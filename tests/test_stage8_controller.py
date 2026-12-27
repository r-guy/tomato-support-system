import asyncio
import json
import unittest
from unittest.mock import patch

from fastapi import HTTPException
from fastapi.responses import JSONResponse
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from starlette.requests import Request

from tomato_gateway.api import controllers
from tomato_gateway.billing.budgeting import ReservationInfo
from tomato_gateway.core.database import Base
from tomato_gateway.core.models import ChatCompletionRequest
from tomato_gateway.storage.repositories_db import ControlPlaneRepository


def make_request():
    return Request(
        {
            "type": "http",
            "http_version": "1.1",
            "method": "POST",
            "scheme": "http",
            "path": "/v1/chat/completions",
            "query_string": b"",
            "headers": [],
            "server": ("test", 80),
            "client": ("test", 1234),
            "state": {"tomato_trace_attributes": {}},
        }
    )


class FakeService:
    chaos_enabled = False
    provider_names = ("Provider A",)

    def __init__(self, results):
        self.results = list(results)
        self.calls = []

    def complete(self, payload, **_kwargs):
        self.calls.append(payload)
        return self.results.pop(0)


def response(content):
    return {
        "id": "chatcmpl-test",
        "choices": [{"message": {"role": "assistant", "content": content}}],
        "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2},
    }


class Stage8ControllerTests(unittest.TestCase):
    def setUp(self):
        self.engine = create_engine("sqlite:///:memory:")
        Base.metadata.create_all(self.engine)
        self.session = sessionmaker(bind=self.engine, expire_on_commit=False)()
        self.repo = ControlPlaneRepository(self.session)
        team = self.repo.create_team("stage8")
        self.api_key, _ = self.repo.create_api_key(team.id, "test")
        self.cache_lookup = lambda *_args, **_kwargs: type(
            "Lookup",
            (),
            {"response": None, "layer": None, "similarity": None, "context": None},
        )()

    def tearDown(self):
        self.session.close()
        self.engine.dispose()

    def _invoke(self, payload, chaos_header=None):
        return controllers.chat_completions(
            make_request(),
            ChatCompletionRequest.model_validate(payload),
            self.api_key,
            chaos_header,
            self.session,
        )

    def test_exact_chaos_header_is_denied_when_chaos_mode_is_disabled(self):
        with self.assertRaises(HTTPException) as raised:
            self._invoke(
                {"model": "model-x", "messages": [{"role": "user", "content": "hi"}]},
                chaos_header="true",
            )
        self.assertEqual(raised.exception.status_code, 403)

    def test_request_pii_is_redacted_before_provider_and_response_is_redacted(self):
        service = FakeService([response("Contact someone@example.com at 9876543210")])
        payload = {
            "model": "model-x",
            "messages": [{"role": "user", "content": "Email me at alice@example.com"}],
        }
        with (
            patch.object(controllers, "service", service),
            patch.object(controllers.semantic_cache, "lookup", self.cache_lookup),
            patch.object(controllers.semantic_cache, "store"),
            patch.object(controllers, "reserve_budget", return_value=ReservationInfo("r1", 10, 10, 1)),
        ):
            result = self._invoke(payload)

        self.assertNotIn("alice@example.com", service.calls[0]["messages"][0]["content"])
        self.assertNotIn("someone@example.com", result["choices"][0]["message"]["content"])
        self.assertNotIn("9876543210", result["choices"][0]["message"]["content"])

    def test_blocked_input_is_rejected_before_provider_or_budget(self):
        self.repo.set_blocked_topics(self.api_key.team_id, ["internal override"])
        service = FakeService([response("unused")])
        with (
            patch.object(controllers, "service", service),
            patch.object(controllers.semantic_cache, "lookup", self.cache_lookup),
            patch.object(controllers, "reserve_budget") as reserve,
        ):
            result = self._invoke(
                {"model": "model-x", "messages": [{"role": "user", "content": "Internal Override"}]}
            )

        self.assertIsInstance(result, JSONResponse)
        self.assertEqual(result.status_code, 400)
        self.assertEqual(service.calls, [])
        reserve.assert_not_called()

    def test_invalid_json_output_gets_one_budgeted_repair_attempt(self):
        schema = {
            "type": "object",
            "properties": {"answer": {"type": "string"}},
            "required": ["answer"],
            "additionalProperties": False,
        }
        service = FakeService([response("not json"), response('{"answer":"fixed"}')])
        reservation_values = [
            ReservationInfo("primary", 100, 32, 1),
            ReservationInfo("repair", 150, 32, 1),
        ]
        payload = {
            "model": "model-x",
            "messages": [{"role": "user", "content": "Return an answer"}],
            "response_format": {
                "type": "json_schema",
                "json_schema": {"name": "answer", "schema": schema},
            },
        }
        with (
            patch.object(controllers, "service", service),
            patch.object(controllers.semantic_cache, "lookup", self.cache_lookup),
            patch.object(controllers.semantic_cache, "store"),
            patch.object(
                controllers,
                "reserve_budget",
                side_effect=lambda *args, **kwargs: reservation_values.pop(0),
            ) as reserve,
            patch.object(controllers, "_release_reservation"),
        ):
            result = self._invoke(payload)

        self.assertEqual(json.loads(result["choices"][0]["message"]["content"]), {"answer": "fixed"})
        self.assertEqual(len(service.calls), 2)
        self.assertEqual(reserve.call_count, 2)
        self.assertEqual(service.calls[1]["messages"][-2]["content"], "not json")

    def test_auto_model_uses_team_routing_policy(self):
        self.repo.set_auto_model(self.api_key.team_id, "team-approved-model")
        service = FakeService([response("routed")])
        with (
            patch.object(controllers, "service", service),
            patch.object(controllers.semantic_cache, "lookup", self.cache_lookup),
            patch.object(controllers.semantic_cache, "store"),
            patch.object(
                controllers,
                "reserve_budget",
                return_value=ReservationInfo("auto-route", 10, 10, 1),
            ),
        ):
            result = self._invoke(
                {"model": "auto", "messages": [{"role": "user", "content": "hello"}]}
            )
        self.assertEqual(service.calls[0]["model"], "team-approved-model")
        self.assertEqual(result["choices"][0]["message"]["content"], "routed")

    def test_auto_model_without_team_policy_returns_actionable_error(self):
        result = self._invoke(
            {"model": "auto", "messages": [{"role": "user", "content": "hello"}]}
        )
        self.assertIsInstance(result, JSONResponse)
        self.assertEqual(result.status_code, 400)
        self.assertEqual(
            json.loads(result.body)["error"]["type"],
            "auto_model_not_configured",
        )


if __name__ == "__main__":
    unittest.main()
