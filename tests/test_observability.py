import os
import unittest
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from unittest.mock import patch

from fastapi import HTTPException
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from tomato_gateway.core.database import Base
from tomato_gateway.core.models_db import TraceRecord, UsageRecord
from tomato_gateway.api.observability import build_dashboard_summary, observability_summary
from tomato_gateway.storage.repositories_db import ControlPlaneRepository


class ObservabilityTests(unittest.TestCase):
    def setUp(self):
        self.engine = create_engine("sqlite:///:memory:")
        Base.metadata.create_all(self.engine)
        self.session = sessionmaker(bind=self.engine, expire_on_commit=False)()
        self.repo = ControlPlaneRepository(self.session)
        self.team = self.repo.create_team("dashboard-team", budget_limit=250)
        self.api_key, _ = self.repo.create_api_key(self.team.id, "dashboard-test")
        now = datetime.now(timezone.utc)
        for index, duration in enumerate((10, 20, 30, 40), start=1):
            self.session.add(
                TraceRecord(
                    event_id=f"trace-event-{index}",
                    trace_id=f"trace-{index}",
                    event_type="http_request",
                    http_method="POST",
                    route="/v1/chat/completions",
                    started_at=now - timedelta(minutes=index),
                    finished_at=now - timedelta(minutes=index) + timedelta(milliseconds=duration),
                    duration_ms=duration,
                    team_id=self.team.id,
                    api_key_id=self.api_key.id,
                    cache_hit=index == 1,
                    error_type="provider_error" if index == 4 else None,
                    status_code=503 if index == 4 else 200,
                )
            )
        self.session.add(
            TraceRecord(
                event_id="health-event",
                trace_id="health-trace",
                event_type="http_request",
                http_method="GET",
                route="/health",
                status_code=200,
                started_at=now,
                finished_at=now,
                duration_ms=1,
                team_id=self.team.id,
                api_key_id=None,
            )
        )
        self.session.add(
            UsageRecord(
                request_id="usage-request",
                team_id=self.team.id,
                api_key_id=self.api_key.id,
                provider_name="Provider A",
                model_name="model-x",
                prompt_tokens=15,
                completion_tokens=5,
                total_tokens=20,
                input_cost_inr=Decimal("0.001"),
                output_cost_inr=Decimal("0.002"),
                total_cost_inr=Decimal("0.003"),
                usage_source="provider",
                created_at=now - timedelta(minutes=1),
            )
        )
        self.session.commit()

    def tearDown(self):
        self.session.close()
        self.engine.dispose()

    def test_dashboard_summarizes_chat_latency_and_period_spend(self):
        summary = build_dashboard_summary(
            self.session,
            since=datetime.now(timezone.utc) - timedelta(hours=1),
        )

        self.assertEqual(summary["latency"]["samples"], 4)
        self.assertEqual(summary["latency"]["p50_ms"], 25)
        self.assertEqual(summary["latency"]["p95_ms"], 38.5)
        self.assertEqual(summary["request_quality"]["requests"], 4)
        self.assertEqual(summary["request_quality"]["errors"], 1)
        self.assertEqual(summary["request_quality"]["error_rate"], 0.25)
        self.assertEqual(summary["request_quality"]["cache_hits"], 1)
        self.assertEqual(summary["request_quality"]["cache_hit_rate"], 0.25)
        self.assertEqual(len(summary["spend_by_team"]), 1)
        spend = summary["spend_by_team"][0]
        self.assertEqual(spend["team_id"], self.team.id)
        self.assertEqual(spend["period_spend_inr"], "0.00300000")
        self.assertEqual(spend["period_requests"], 1)
        self.assertEqual(spend["period_prompt_tokens"], 15)

    def test_dashboard_team_filter_and_missing_team(self):
        since = datetime.now(timezone.utc) - timedelta(hours=1)
        summary = build_dashboard_summary(self.session, since=since, team_id=self.team.id)
        self.assertEqual(summary["team_filter"], self.team.id)
        self.assertEqual(len(summary["spend_by_team"]), 1)

        with self.assertRaises(HTTPException) as raised:
            build_dashboard_summary(self.session, since=since, team_id=999)
        self.assertEqual(raised.exception.status_code, 404)

    def test_dashboard_route_requires_configured_admin_token(self):
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("TOMATO_ADMIN_TOKEN", None)
            with self.assertRaises(HTTPException) as disabled:
                observability_summary(db=self.session)
        self.assertEqual(disabled.exception.status_code, 503)

        with patch.dict(os.environ, {"TOMATO_ADMIN_TOKEN": "test-secret"}):
            with self.assertRaises(HTTPException) as unauthorized:
                observability_summary(db=self.session, x_tomato_admin_token="wrong")
            self.assertEqual(unauthorized.exception.status_code, 401)

            result = observability_summary(
                since_hours=24,
                team_id=self.team.id,
                x_tomato_admin_token="test-secret",
                db=self.session,
            )
        self.assertEqual(result["team_filter"], self.team.id)
        self.assertEqual(result["latency"]["samples"], 4)


if __name__ == "__main__":
    unittest.main()
