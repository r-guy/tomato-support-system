import json
import unittest

from tomato_gateway.security.guardrails import (
    BlockedTopicError,
    GuardrailPolicy,
    _StreamTextGuard,
    get_json_schema,
    guard_stream,
    redact_pii,
    redact_response,
    request_has_blocked_topic,
    response_has_blocked_topic,
    sanitize_request_payload,
    validate_json_response,
)


class GuardrailTests(unittest.TestCase):
    def test_redacts_indian_phone_email_aadhaar_and_pan(self):
        source = (
            "Call +91 98765 43210 or mail person@example.com. "
            "Aadhaar 2345 6789 0123; PAN ABCDE1234F."
        )
        redacted = redact_pii(source)
        self.assertNotIn("+91 98765 43210", redacted)
        self.assertNotIn("person@example.com", redacted)
        self.assertNotIn("2345 6789 0123", redacted)
        self.assertNotIn("ABCDE1234F", redacted)
        self.assertIn("[REDACTED_PHONE]", redacted)
        self.assertIn("[REDACTED_EMAIL]", redacted)
        self.assertIn("[REDACTED_AADHAAR]", redacted)
        self.assertIn("[REDACTED_PAN]", redacted)

    def test_input_and_output_redaction_do_not_mutate_originals(self):
        payload = {
            "messages": [{"role": "user", "content": "Email a@b.example and call 9876543210"}]
        }
        policy = GuardrailPolicy()
        sanitized = sanitize_request_payload(payload, policy)
        self.assertIn("a@b.example", payload["messages"][0]["content"])
        self.assertNotIn("a@b.example", sanitized["messages"][0]["content"])

        response = {
            "choices": [{"message": {"role": "assistant", "content": "Contact a@b.example"}}]
        }
        safe_response = redact_response(response, policy)
        self.assertIn("a@b.example", response["choices"][0]["message"]["content"])
        self.assertNotIn("a@b.example", safe_response["choices"][0]["message"]["content"])

    def test_blocked_topics_are_literal_case_insensitive_phrases(self):
        policy = GuardrailPolicy(blocked_topics=("internal refund override",))
        request = {"messages": [{"role": "user", "content": "INTERNAL REFUND OVERRIDE please"}]}
        response = {
            "choices": [{"message": {"role": "assistant", "content": "internal refund override"}}]
        }
        self.assertTrue(request_has_blocked_topic(request, policy))
        self.assertTrue(response_has_blocked_topic(response, policy))
        self.assertFalse(request_has_blocked_topic({"messages": [{"content": "refund"}]}, policy))

    def test_json_schema_validation_and_schema_errors(self):
        payload = {
            "response_format": {
                "type": "json_schema",
                "json_schema": {
                    "name": "answer",
                    "schema": {
                        "type": "object",
                        "properties": {"ok": {"type": "boolean"}},
                        "required": ["ok"],
                        "additionalProperties": False,
                    },
                },
            }
        }
        schema = get_json_schema(payload)
        self.assertTrue(
            validate_json_response(
                {"choices": [{"message": {"content": json.dumps({"ok": True})}}]},
                schema,
            )
        )
        self.assertFalse(
            validate_json_response(
                {"choices": [{"message": {"content": json.dumps({"ok": "yes"})}}]},
                schema,
            )
        )
        with self.assertRaises(ValueError):
            get_json_schema(
                {
                    "response_format": {
                        "type": "json_schema",
                        "json_schema": {"schema": {"type": "not-a-json-type"}},
                    }
                }
            )
        with self.assertRaises(ValueError):
            get_json_schema(
                {
                    "response_format": {
                        "type": "json_schema",
                        "json_schema": {
                            "schema": {"$ref": "https://example.invalid/schema.json"}
                        },
                    }
                }
            )

    def test_stream_redacts_pii_split_across_sse_deltas(self):
        frames = [
            b'data: {"choices":[{"index":0,"delta":{"content":"Contact person@"}}]}\n\n',
            b'data: {"choices":[{"index":0,"delta":{"content":"example.com or 98765"}}]}\n\n',
            b'data: {"choices":[{"index":0,"delta":{"content":"43210"}}]}\n\n',
            b"data: [DONE]\n\n",
        ]
        output = b"".join(guard_stream(iter(frames), GuardrailPolicy()))
        self.assertNotIn(b"person@example.com", output)
        self.assertNotIn(b"9876543210", output)
        self.assertIn(b"[REDACTED_EMAIL]", output)
        self.assertIn(b"[REDACTED_PHONE]", output)
        self.assertTrue(output.endswith(b"data: [DONE]\n\n"))

    def test_stream_blocks_phrase_split_across_sse_deltas(self):
        frames = [
            b'data: {"choices":[{"index":0,"delta":{"content":"safe text internal refund"}}]}\n\n',
            b'data: {"choices":[{"index":0,"delta":{"content":" override leaked"}}]}\n\n',
            b"data: [DONE]\n\n",
        ]
        output = b"".join(
            guard_stream(
                iter(frames),
                GuardrailPolicy(blocked_topics=("internal refund override",)),
            )
        )
        self.assertNotIn(b"internal refund override", output.lower())
        self.assertIn(b"content_policy_violation", output)
        self.assertNotIn(b"[DONE]", output)

    def test_stream_text_guard_retains_incomplete_sensitive_suffix(self):
        guard = _StreamTextGuard(GuardrailPolicy())
        first = guard.feed(0, ("content",), "call 98765")
        second = guard.feed(0, ("content",), "43210", final=True)
        self.assertEqual(first, "")
        self.assertNotIn("9876543210", second)
        self.assertIn("[REDACTED_PHONE]", second)


if __name__ == "__main__":
    unittest.main()
