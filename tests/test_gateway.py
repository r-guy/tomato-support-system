import unittest
import os
from unittest.mock import patch

import requests

from tomato_gateway.core.config import GatewayConfig, ProviderConfig
from tomato_gateway.providers.resilience import CircuitBreaker, CircuitState
from tomato_gateway.providers.services import ChatService


def response(status=200, payload=None, body=None, headers=None):
    result = requests.Response()
    result.status_code = status
    result.headers.update(headers or {})
    result._content = body if body is not None else __import__("json").dumps(payload or {}).encode()
    result.close = lambda: None
    result.iter_content = lambda chunk_size=8192: iter((result.content,))
    return result


def config(*providers, **overrides):
    values = {
        "providers": tuple(providers),
        "max_attempts": 2,
        "retry_base_delay": 0,
        "circuit_failure_threshold": 2,
        "circuit_recovery_seconds": 10,
    }
    values.update(overrides)
    return GatewayConfig(**values)


class GatewayStageTests(unittest.TestCase):
    def setUp(self):
        self.a = ProviderConfig("Provider A", "https://a.example/v1/chat/completions", "key-a")
        self.b = ProviderConfig("Provider B", "https://b.example/v1/chat/completions", "key-b")

    def test_from_env_accepts_local_shared_url_and_provider_key_aliases(self):
        with patch.dict(
            os.environ,
            {
                "PROVIDER_BASE_URL": "https://compatible.example/v1",
                "PROVIDER_A_KEY": "secret-a",
                "PROVIDER_B_KEY": "secret-b",
            },
            clear=True,
        ):
            loaded = GatewayConfig.from_env()

        self.assertEqual(len(loaded.providers), 2)
        self.assertEqual(
            loaded.providers[0].url,
            "https://compatible.example/v1/chat/completions",
        )
        self.assertEqual(loaded.providers[0].api_key, "secret-a")
        self.assertEqual(loaded.providers[1].api_key, "secret-b")

    @patch("tomato_gateway.providers.services.requests.post")
    def test_stage1_forwards_openai_payload_and_auth(self, post):
        post.return_value = response(payload={"choices": [{"message": {"content": "ok"}}]})
        service = ChatService(config(self.a))
        payload = {"model": "m", "messages": [{"role": "user", "content": "hi"}]}

        result = service.complete(payload)

        self.assertEqual(result["choices"][0]["message"]["content"], "ok")
        args, kwargs = post.call_args
        self.assertEqual(args[0], self.a.url)
        self.assertEqual(kwargs["json"], payload)
        self.assertEqual(kwargs["headers"]["Authorization"], "Bearer key-a")
        self.assertEqual(kwargs["timeout"], (3.05, 60.0))

    @patch("tomato_gateway.providers.services.requests.post")
    def test_stage2_round_robin_and_chaos_fallback(self, post):
        post.side_effect = [
            response(payload={"provider": "a"}),
            response(payload={"provider": "b"}),
        ]
        service = ChatService(config(self.a, self.b, chaos_enabled=True))

        self.assertEqual(service.complete({"model": "m", "messages": []})["provider"], "a")
        self.assertEqual(service.complete({"model": "m", "messages": []})["provider"], "b")

        post.side_effect = None
        post.return_value = response(payload={"provider": "b"})
        self.assertEqual(
            service.complete({"model": "m", "messages": []}, chaos=True)["provider"],
            "b",
        )
        self.assertEqual(post.call_args.args[0], self.b.url)

    @patch("tomato_gateway.providers.services.time.sleep")
    @patch("tomato_gateway.providers.services.requests.post")
    def test_stage3_retries_then_falls_back(self, post, _sleep):
        post.side_effect = [
            response(status=503),
            response(status=503),
            response(payload={"provider": "b"}),
        ]
        service = ChatService(config(self.a, self.b))

        result = service.complete({"model": "m", "messages": []})

        self.assertEqual(result["provider"], "b")
        self.assertEqual(post.call_count, 3)
        self.assertEqual(service._breakers[self.a.name].state, CircuitState.CLOSED)

    def test_stage3_breaker_opens_and_allows_half_open_probe(self):
        breaker = CircuitBreaker(failure_threshold=2, recovery_seconds=5)
        breaker.record_failure(now=10)
        self.assertEqual(breaker.state, CircuitState.CLOSED)
        breaker.record_failure(now=11)
        self.assertEqual(breaker.state, CircuitState.OPEN)
        self.assertFalse(breaker.allow_request(now=15))
        self.assertTrue(breaker.allow_request(now=16))
        self.assertEqual(breaker.state, CircuitState.HALF_OPEN)
        self.assertFalse(breaker.allow_request(now=16))
        breaker.record_success()
        self.assertEqual(breaker.state, CircuitState.CLOSED)

    @patch("tomato_gateway.providers.services.requests.post")
    def test_streaming_returns_real_provider_response(self, post):
        upstream = response(body=b"data: {\"choices\": []}\n\ndata: [DONE]\n\n")
        post.return_value = upstream
        service = ChatService(config(self.a))

        stream = service.open_stream({"model": "m", "messages": [], "stream": True})

        self.assertEqual(b"".join(service.stream_content(stream)), upstream.content)
        self.assertTrue(post.call_args.kwargs["stream"])

    @patch("tomato_gateway.providers.services.requests.post")
    def test_non_stream_usage_callback_receives_provider_counts(self, post):
        usage = {"prompt_tokens": 12, "completion_tokens": 5, "total_tokens": 17}
        post.return_value = response(payload={"choices": [], "usage": usage})
        service = ChatService(config(self.a))
        captured = []

        service.complete(
            {"model": "m", "messages": []},
            on_usage=lambda provider, model, counts: captured.append((provider, model, counts)),
        )

        self.assertEqual(captured, [("Provider A", "m", usage)])

    @patch("tomato_gateway.providers.services.requests.post")
    def test_stream_usage_callback_reads_final_usage_event(self, post):
        usage = {"prompt_tokens": 9, "completion_tokens": 3, "total_tokens": 12}
        event = (
            b'data: {"choices":[]}\n\n'
            + b'data: {"choices":[],"usage":'
            + __import__("json").dumps(usage).encode()
            + b"}\n\n"
            + b"data: [DONE]\n\n"
        )
        post.return_value = response(body=event)
        service = ChatService(config(self.a))
        captured = []

        stream = service.open_stream(
            {"model": "m", "messages": [], "stream": True},
            on_usage=lambda provider, model, counts: captured.append((provider, model, counts)),
        )
        body = b"".join(service.stream_content(stream))

        self.assertEqual(body, event)
        self.assertEqual(captured, [("Provider A", "m", usage)])


if __name__ == "__main__":
    unittest.main()
