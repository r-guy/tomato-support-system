import hashlib
import json
import logging
import math
import os
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any

import requests
from sqlalchemy.dialects.postgresql import insert as postgres_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.orm import Session

from ..core.models_db import SemanticCacheEntry
from .repositories_db import ControlPlaneRepository

logger = logging.getLogger(__name__)
EMBEDDING_DIMENSIONS = 1024
DEFAULT_SIMILARITY_THRESHOLD = 0.92
DEFAULT_CACHE_TTL_SECONDS = 3600


@dataclass(frozen=True)
class CacheContext:
    team_id: int
    model_name: str
    embedding_model: str
    fingerprint: str
    cache_signature: str
    embedding: list[float] | None
    ttl_seconds: int
    similarity_threshold: float
    redis_key: str


@dataclass(frozen=True)
class CacheLookup:
    response: dict[str, Any] | None
    layer: str | None
    similarity: float | None
    context: CacheContext | None


class EmbeddingClient:
    """OpenAI-compatible embeddings client, defaulting to Neon AI Gateway."""

    def __init__(self):
        self.base_url = (
            os.getenv("NEON_AI_GATEWAY_BASE_URL", "").strip()
            or os.getenv("EMBEDDING_API_BASE_URL", "").strip()
        )
        self.api_key = (
            os.getenv("NEON_AI_GATEWAY_TOKEN", "").strip()
            or os.getenv("EMBEDDING_API_KEY", "").strip()
        )
        self.model = os.getenv("SEMANTIC_EMBEDDING_MODEL", "qwen3-embedding-0-6b").strip()
        self.enabled = bool(self.base_url and self.api_key and self.model)

    def embed(self, text: str, *, is_query: bool) -> list[float] | None:
        if not self.enabled or not text.strip():
            return None
        base_url = self.base_url.rstrip("/")
        if base_url.endswith("/v1/embeddings"):
            url = base_url
        elif base_url.endswith("/v1"):
            url = f"{base_url}/embeddings"
        else:
            url = f"{base_url}/v1/embeddings"

        model_input = text
        if is_query and self.model.startswith("qwen3-embedding"):
            model_input = (
                "Instruct: Given a support conversation, retrieve a similar prior support conversation\n"
                f"Query: {text}"
            )
        try:
            response = requests.post(
                url,
                headers={"Authorization": f"Bearer {self.api_key}"},
                json={
                    "model": self.model,
                    "input": model_input,
                    "dimensions": EMBEDDING_DIMENSIONS,
                    "encoding_format": "float",
                },
                timeout=(3.05, 20.0),
            )
            response.raise_for_status()
            items = response.json().get("data", [])
            embedding = items[0].get("embedding") if items else None
            if not isinstance(embedding, list) or len(embedding) != EMBEDDING_DIMENSIONS:
                logger.warning("Embedding endpoint returned an unexpected vector shape.")
                return None
            vector = [float(value) for value in embedding]
            if not all(math.isfinite(value) for value in vector):
                logger.warning("Embedding endpoint returned non-finite vector values.")
                return None
            return vector
        except (requests.exceptions.RequestException, ValueError, TypeError, KeyError, IndexError):
            logger.warning("Embedding request failed; semantic cache will miss.", exc_info=True)
            return None


class SemanticCache:
    def __init__(self, redis_client=None, embedding_client: EmbeddingClient | None = None):
        self.embedding_client = embedding_client or EmbeddingClient()
        self._redis = redis_client
        if self._redis is None:
            redis_url = os.getenv("REDIS_URL", "").strip()
            if redis_url:
                try:
                    import redis

                    self._redis = redis.Redis.from_url(redis_url, decode_responses=True)
                except Exception:
                    logger.exception("Could not configure Redis; Redis cache layer is disabled.")

    @staticmethod
    def _message_text(payload: dict[str, Any]) -> str | None:
        messages = payload.get("messages")
        if not isinstance(messages, list) or not messages:
            return None
        for message in messages:
            if not isinstance(message, dict) or not isinstance(message.get("content"), str):
                return None
        # Approximate matching must never disregard system/developer/history
        # instructions. Only compare the final user turn, and keep all preceding
        # messages in the exact-match signature.
        last_message = messages[-1]
        if last_message.get("role") != "user" or not last_message["content"].strip():
            return None
        return last_message["content"]

    @staticmethod
    def _fingerprints(payload: dict[str, Any]) -> tuple[str, str]:
        canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
        fingerprint = hashlib.sha256(canonical.encode("utf-8")).hexdigest()
        messages = payload.get("messages")
        signature_payload = {key: value for key, value in payload.items() if key != "messages"}
        if isinstance(messages, list) and messages:
            signature_payload["context_messages"] = messages[:-1]
        signature = json.dumps(
            signature_payload,
            sort_keys=True,
            separators=(",", ":"),
            ensure_ascii=False,
        )
        return fingerprint, hashlib.sha256(signature.encode("utf-8")).hexdigest()

    @staticmethod
    def _policy(db: Session, team_id: int) -> tuple[bool, float, int]:
        values = ControlPlaneRepository(db).get_semantic_cache_policy(team_id)
        enabled, threshold, ttl = values
        return (
            enabled,
            min(1.0, max(0.0, threshold)),
            min(30 * 24 * 60 * 60, max(1, ttl)),
        )

    @staticmethod
    def cached_response(response: dict[str, Any]) -> dict[str, Any]:
        # Return a fresh OpenAI-shaped response, but do not replay the original
        # provider usage as if the cache hit called a model again.
        cached = json.loads(json.dumps(response, ensure_ascii=False))
        cached["id"] = f"chatcmpl-cache-{hashlib.sha256(os.urandom(16)).hexdigest()[:16]}"
        cached["created"] = int(datetime.now(timezone.utc).timestamp())
        if isinstance(cached.get("usage"), dict):
            cached["usage"].update(prompt_tokens=0, completion_tokens=0, total_tokens=0)
        return cached

    def _redis_get(self, key: str) -> dict[str, Any] | None:
        if self._redis is None:
            return None
        try:
            value = self._redis.get(key)
            if value is None:
                return None
            result = json.loads(value)
            return result if isinstance(result, dict) else None
        except Exception:
            logger.warning("Redis cache lookup failed.", exc_info=True)
            return None

    def _redis_set(self, key: str, response: dict[str, Any], ttl_seconds: int) -> None:
        if self._redis is None:
            return
        try:
            self._redis.setex(
                key,
                ttl_seconds,
                json.dumps(response, separators=(",", ":"), ensure_ascii=False),
            )
        except Exception:
            logger.warning("Redis cache write failed.", exc_info=True)

    def lookup(
        self,
        db: Session,
        team_id: int,
        payload: dict[str, Any],
        *,
        bypass: bool = False,
    ) -> CacheLookup:
        try:
            enabled, threshold, ttl_seconds = self._policy(db, team_id)
        except Exception:
            db.rollback()
            logger.warning("Semantic-cache policy lookup failed; bypassing cache.", exc_info=True)
            return CacheLookup(None, None, None, None)
        if (
            bypass
            or not enabled
            or payload.get("stream")
            or payload.get("temperature") != 0
            or payload.get("tools")
            or payload.get("n", 1) != 1
        ):
            return CacheLookup(None, None, None, None)

        request_text = self._message_text(payload)
        if request_text is None:
            return CacheLookup(None, None, None, None)
        fingerprint, signature = self._fingerprints(payload)
        embedding_model = self.embedding_client.model
        redis_key = f"tomato:semantic:{team_id}:{payload.get('model', '')}:{fingerprint}"
        context = CacheContext(
            team_id=team_id,
            model_name=str(payload.get("model", "")),
            embedding_model=embedding_model,
            fingerprint=fingerprint,
            cache_signature=signature,
            embedding=None,
            ttl_seconds=ttl_seconds,
            similarity_threshold=threshold,
            redis_key=redis_key,
        )

        cached = self._redis_get(redis_key)
        if cached is not None:
            return CacheLookup(self.cached_response(cached), "redis_exact", 1.0, context)

        now = datetime.now(timezone.utc)
        try:
            exact = (
                db.query(SemanticCacheEntry)
                .filter(
                    SemanticCacheEntry.team_id == team_id,
                    SemanticCacheEntry.model_name == context.model_name,
                    SemanticCacheEntry.input_fingerprint == fingerprint,
                    SemanticCacheEntry.expires_at > now,
                )
                .one_or_none()
            )
            if exact is not None:
                self._redis_set(redis_key, exact.response_json, ttl_seconds)
                return CacheLookup(
                    self.cached_response(exact.response_json),
                    "postgres_exact",
                    1.0,
                    context,
                )
        except Exception:
            db.rollback()
            logger.warning("Postgres exact-cache lookup failed.", exc_info=True)

        try:
            embedding = self.embedding_client.embed(request_text, is_query=True)
        except Exception:
            logger.warning("Query embedding failed; bypassing semantic lookup.", exc_info=True)
            return CacheLookup(None, None, None, context)
        if embedding is None:
            return CacheLookup(None, None, None, context)
        context = CacheContext(
            team_id=context.team_id,
            model_name=context.model_name,
            embedding_model=context.embedding_model,
            fingerprint=context.fingerprint,
            cache_signature=context.cache_signature,
            embedding=embedding,
            ttl_seconds=context.ttl_seconds,
            similarity_threshold=context.similarity_threshold,
            redis_key=context.redis_key,
        )
        try:
            distance = SemanticCacheEntry.prompt_embedding.cosine_distance(embedding)
            match = (
                db.query(SemanticCacheEntry, distance.label("distance"))
                .filter(
                    SemanticCacheEntry.team_id == team_id,
                    SemanticCacheEntry.model_name == context.model_name,
                    SemanticCacheEntry.embedding_model == embedding_model,
                    SemanticCacheEntry.cache_signature == signature,
                    SemanticCacheEntry.prompt_embedding.isnot(None),
                    SemanticCacheEntry.expires_at > now,
                )
                .order_by(distance)
                .limit(1)
                .first()
            )
        except Exception:
            db.rollback()
            logger.warning("Postgres semantic-cache lookup failed.", exc_info=True)
            return CacheLookup(None, None, None, context)

        if match is None:
            return CacheLookup(None, None, None, context)
        entry, distance_value = match
        similarity = 1.0 - float(distance_value)
        if similarity < threshold:
            return CacheLookup(None, None, similarity, context)
        remaining_ttl = max(1, int((entry.expires_at - now).total_seconds()))
        self._redis_set(redis_key, entry.response_json, remaining_ttl)
        return CacheLookup(
            self.cached_response(entry.response_json),
            "pgvector",
            similarity,
            context,
        )

    def store(
        self,
        db: Session,
        context: CacheContext | None,
        response: dict[str, Any],
    ) -> None:
        if context is None:
            return
        now = datetime.now(timezone.utc)
        expires_at = now + timedelta(seconds=context.ttl_seconds)
        response_text = self._response_text(response)
        try:
            response_embedding = (
                self.embedding_client.embed(response_text, is_query=False)
                if context.embedding is not None and response_text
                else None
            )
        except Exception:
            logger.warning("Response embedding failed; storing exact cache entry only.", exc_info=True)
            response_embedding = None
        dialect = db.get_bind().dialect.name
        if dialect == "postgresql":
            insert = postgres_insert
        elif dialect == "sqlite":
            insert = sqlite_insert
        else:
            logger.warning("Unsupported DB dialect for semantic cache persistence: %s", dialect)
            self._redis_set(context.redis_key, response, context.ttl_seconds)
            return

        db.query(SemanticCacheEntry).filter(
            SemanticCacheEntry.team_id == context.team_id,
            SemanticCacheEntry.expires_at <= now,
        ).delete(synchronize_session=False)
        statement = insert(SemanticCacheEntry).values(
            team_id=context.team_id,
            model_name=context.model_name,
            embedding_model=context.embedding_model,
            input_fingerprint=context.fingerprint,
            cache_signature=context.cache_signature,
            prompt_embedding=context.embedding,
            response_embedding=response_embedding,
            response_json=response,
            created_at=now,
            expires_at=expires_at,
        )
        statement = statement.on_conflict_do_update(
            index_elements=[
                SemanticCacheEntry.team_id,
                SemanticCacheEntry.model_name,
                SemanticCacheEntry.input_fingerprint,
            ],
            set_={
                "embedding_model": context.embedding_model,
                "cache_signature": context.cache_signature,
                "prompt_embedding": context.embedding,
                "response_embedding": response_embedding,
                "response_json": response,
                "created_at": now,
                "expires_at": expires_at,
            },
        )
        try:
            db.execute(statement)
            db.commit()
        except Exception:
            db.rollback()
            logger.warning("Postgres semantic-cache write failed.", exc_info=True)
        self._redis_set(context.redis_key, response, context.ttl_seconds)

    @staticmethod
    def _response_text(response: dict[str, Any]) -> str | None:
        choices = response.get("choices")
        if not isinstance(choices, list) or not choices:
            return None
        message = choices[0].get("message") if isinstance(choices[0], dict) else None
        content = message.get("content") if isinstance(message, dict) else None
        return content if isinstance(content, str) and content.strip() else None
