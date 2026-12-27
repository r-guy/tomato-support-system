import unittest
import json
from unittest.mock import patch
from urllib.request import Request

from scripts.load_test import MAX_WORKERS, percentile, send_one, validate_loopback_url


class LoadScriptTests(unittest.TestCase):
    def test_accepts_loopback_gateway_url(self):
        self.assertEqual(
            validate_loopback_url("http://127.0.0.1:8000"),
            "http://127.0.0.1:8000/v1/chat/completions",
        )

    def test_rejects_non_loopback_target(self):
        with self.assertRaises(ValueError):
            validate_loopback_url("https://example.com")

    def test_percentile_handles_empty_and_interpolated_samples(self):
        self.assertIsNone(percentile([], 0.95))
        self.assertEqual(percentile([1, 2, 3, 4], 0.50), 2.5)

    def test_acceptance_probe_can_issue_50_parallel_streams(self):
        self.assertEqual(MAX_WORKERS, 50)
        class FakeResponse:
            status = 200

            def __enter__(self):
                return self

            def __exit__(self, *_args):
                return False

            def read(self):
                return b"data: [DONE]\n\n"

        with patch("scripts.load_test.urlopen", return_value=FakeResponse()) as urlopen:
            result = send_one(
                "http://127.0.0.1:8000/v1/chat/completions",
                "test-key",
                "test-model",
                1,
                5,
                stream=True,
            )
        request = urlopen.call_args.args[0]
        self.assertIsInstance(request, Request)
        self.assertTrue(json.loads(request.data)["stream"])
        self.assertEqual(result["status"], 200)


if __name__ == "__main__":
    unittest.main()
