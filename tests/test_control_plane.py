import hashlib
import unittest
from datetime import datetime, timezone

from fastapi import HTTPException
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from starlette.requests import Request

from tomato_gateway.security.auth import (
    _extract_raw_api_key,
    check_rate_limit,
    consume_rate_limit,
    enforce_rate_limit,
    require_api_key,
)
from tomato_gateway.core.database import Base
from tomato_gateway.core.models_db import ApiKey
from tomato_gateway.storage.repositories_db import ControlPlaneRepository


def request_with_trace_state():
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


class ControlPlaneTests(unittest.TestCase):
    def setUp(self):
        self.engine = create_engine("sqlite:///:memory:")
        Base.metadata.create_all(self.engine)
        self.session = sessionmaker(bind=self.engine, expire_on_commit=False)()
        self.repo = ControlPlaneRepository(self.session)

    def tearDown(self):
        self.session.close()
        self.engine.dispose()

    def test_api_keys_are_one_time_secrets_stored_as_hashes(self):
        team = self.repo.create_team("support", rate_limit_per_minute=5)
        api_key, raw_key = self.repo.create_api_key(team.id, "service")

        self.assertTrue(raw_key.startswith("tk_"))
        self.assertEqual(api_key.key_hash, hashlib.sha256(raw_key.encode()).hexdigest())
        self.assertNotEqual(api_key.key_hash, raw_key)
        self.assertEqual(self.repo.get_active_api_key(raw_key).id, api_key.id)
        self.assertEqual(self.repo.get_team_rate_limit(team.id), 5)

    def test_per_key_limit_overrides_team_policy_and_returns_429(self):
        team = self.repo.create_team("support", rate_limit_per_minute=10)
        api_key, _ = self.repo.create_api_key(team.id, "restricted", rate_limit_per_minute=2)
        now = datetime(2026, 12, 27, 12, 1, 25, tzinfo=timezone.utc)

        self.assertEqual(consume_rate_limit(self.session, api_key, now)[1], 2)
        self.assertEqual(consume_rate_limit(self.session, api_key, now)[0], 2)
        count, limit = consume_rate_limit(self.session, api_key, now)

        self.assertEqual(count, 3)
        self.assertEqual(limit, 2)
        with self.assertRaises(HTTPException) as raised:
            check_rate_limit(count, limit, now)
        self.assertEqual(raised.exception.status_code, 429)
        self.assertEqual(raised.exception.headers["Retry-After"], "35")

    def test_rate_limit_counter_resets_on_next_minute(self):
        team = self.repo.create_team("support")
        api_key, _ = self.repo.create_api_key(team.id, "service", rate_limit_per_minute=1)

        count, _ = consume_rate_limit(
            self.session,
            api_key,
            datetime(2026, 12, 27, 12, 1, 59, tzinfo=timezone.utc),
        )
        self.assertEqual(count, 1)
        count, _ = consume_rate_limit(
            self.session,
            api_key,
            datetime(2026, 12, 27, 12, 2, 0, tzinfo=timezone.utc),
        )
        self.assertEqual(count, 1)

    def test_key_can_be_revoked_and_bearer_header_is_parsed(self):
        team = self.repo.create_team("support")
        api_key, raw_key = self.repo.create_api_key(team.id, "service")

        self.assertEqual(_extract_raw_api_key(f"Bearer {raw_key}", None), raw_key)
        self.assertEqual(
            require_api_key(request_with_trace_state(), f"Bearer {raw_key}", None, self.session).id,
            api_key.id,
        )
        self.assertTrue(self.repo.revoke_api_key(api_key.id))
        self.assertIsNone(self.repo.get_active_api_key(raw_key))

    def test_auth_dependency_rejects_missing_key_and_rate_dependency_returns_429(self):
        team = self.repo.create_team("support")
        api_key, raw_key = self.repo.create_api_key(team.id, "service", rate_limit_per_minute=1)

        with self.assertRaises(HTTPException) as missing:
            require_api_key(request_with_trace_state(), None, None, self.session)
        self.assertEqual(missing.exception.status_code, 401)

        authenticated = require_api_key(
            request_with_trace_state(),
            f"Bearer {raw_key}",
            None,
            self.session,
        )
        self.assertEqual(enforce_rate_limit(authenticated, self.session).id, api_key.id)
        with self.assertRaises(HTTPException) as limited:
            enforce_rate_limit(authenticated, self.session)
        self.assertEqual(limited.exception.status_code, 429)

    def test_guardrail_policy_defaults_to_redaction_and_configures_blocked_phrases(self):
        team = self.repo.create_team("support")
        self.assertEqual(self.repo.get_guardrail_settings(team.id), (True, ()))

        self.repo.set_pii_redaction(team.id, False)
        self.repo.set_blocked_topics(team.id, [" refund fraud ", "REFUND FRAUD", "unsafe topic"])

        self.assertEqual(
            self.repo.get_guardrail_settings(team.id),
            (False, ("refund fraud", "unsafe topic")),
        )


if __name__ == "__main__":
    unittest.main()
