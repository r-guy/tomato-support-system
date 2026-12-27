import json
import unittest
from datetime import datetime, timezone

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from tomato_gateway.core.database import Base
from tomato_gateway.core.models_db import SemanticCacheEntry
from tomato_gateway.storage.repositories_db import ControlPlaneRepository
from tomato_gateway.storage.semantic_cache import SemanticCache


class RedisStub:
    def __init__(self):
        self.values = {}

    def get(self, key):
        return self.values.get(key)

    def setex(self, key, ttl, value):
        self.values[key] = value
        return True


class EmbeddingStub:
    model = "test-embedding"

    def embed(self, _text, *, is_query):
        return None


class SemanticCacheTests(unittest.TestCase):
    def setUp(self):
        self.engine = create_engine("sqlite:///:memory:")
        Base.metadata.create_all(self.engine)
        self.session = sessionmaker(bind=self.engine, expire_on_commit=False)()
        self.repo = ControlPlaneRepository(self.session)
        self.team = self.repo.create_team("cache-test")
        self.payload = {
            "model": "model-x",
            "messages": [{"role": "user", "content": "What is the return policy?"}],
            "temperature": 0,
            "max_tokens": 64,
        }
        self.response = {
            "id": "chatcmpl-original",
            "created": 123,
            "choices": [{"message": {"role": "assistant", "content": "Returns are accepted."}}],
            "usage": {"prompt_tokens": 10, "completion_tokens": 4, "total_tokens": 14},
        }

    def tearDown(self):
        self.session.close()
        self.engine.dispose()

    def test_cache_is_off_until_team_opts_in(self):
        cache = SemanticCache(redis_client=RedisStub(), embedding_client=EmbeddingStub())
        result = cache.lookup(self.session, self.team.id, self.payload)
        self.assertIsNone(result.response)
        self.assertIsNone(result.context)

    def test_exact_redis_hit_returns_zero_usage_and_fresh_response_id(self):
        self.repo.set_semantic_cache_policy(self.team.id, True, 0.9, 600)
        redis = RedisStub()
        fingerprint, _ = SemanticCache._fingerprints(self.payload)
        key = f"tomato:semantic:{self.team.id}:model-x:{fingerprint}"
        redis.setex(key, 600, json.dumps(self.response))
        cache = SemanticCache(redis_client=redis, embedding_client=EmbeddingStub())

        result = cache.lookup(self.session, self.team.id, self.payload)

        self.assertEqual(result.layer, "redis_exact")
        self.assertEqual(result.response["usage"]["total_tokens"], 0)
        self.assertNotEqual(result.response["id"], self.response["id"])

    def test_postgres_exact_cache_uses_team_scope_and_ttl(self):
        self.repo.set_semantic_cache_policy(self.team.id, True, 0.9, 600)
        cache = SemanticCache(redis_client=None, embedding_client=EmbeddingStub())

        miss = cache.lookup(self.session, self.team.id, self.payload)
        self.assertIsNotNone(miss.context)
        cache.store(self.session, miss.context, self.response)
        hit = cache.lookup(self.session, self.team.id, self.payload)

        self.assertEqual(hit.layer, "postgres_exact")
        self.assertEqual(hit.response["choices"][0]["message"]["content"], "Returns are accepted.")
        stored = self.session.query(SemanticCacheEntry).one()
        self.assertEqual(stored.team_id, self.team.id)
        self.assertIsNone(stored.prompt_embedding)
        expires_at = stored.expires_at.replace(tzinfo=timezone.utc)
        self.assertGreater(expires_at, datetime.now(timezone.utc))

    def test_stochastic_or_tool_requests_bypass_cache(self):
        self.repo.set_semantic_cache_policy(self.team.id, True, 0.9, 600)
        cache = SemanticCache(redis_client=RedisStub(), embedding_client=EmbeddingStub())
        stochastic = {**self.payload, "temperature": 0.4}
        with_tools = {**self.payload, "tools": [{"type": "function"}]}

        self.assertIsNone(cache.lookup(self.session, self.team.id, stochastic).context)
        self.assertIsNone(cache.lookup(self.session, self.team.id, with_tools).context)

    def test_semantic_signature_preserves_system_and_history_context(self):
        payload_a = {
            **self.payload,
            "messages": [
                {"role": "system", "content": "Answer as a concise support agent."},
                {"role": "user", "content": "Can I return this?"},
            ],
        }
        payload_b = {
            **self.payload,
            "messages": [
                {"role": "system", "content": "Never approve returns."},
                {"role": "user", "content": "Can I return this?"},
            ],
        }
        self.assertNotEqual(
            SemanticCache._fingerprints(payload_a)[1],
            SemanticCache._fingerprints(payload_b)[1],
        )
        self.assertEqual(SemanticCache._message_text(payload_a), "Can I return this?")

    def test_chaos_requests_skip_cache(self):
        self.repo.set_semantic_cache_policy(self.team.id, True, 0.9, 600)
        cache = SemanticCache(redis_client=RedisStub(), embedding_client=EmbeddingStub())
        result = cache.lookup(self.session, self.team.id, self.payload, bypass=True)
        self.assertIsNone(result.context)


if __name__ == "__main__":
    unittest.main()
