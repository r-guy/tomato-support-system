import unittest
from decimal import Decimal
from unittest.mock import patch

from fastapi import BackgroundTasks
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from tomato_gateway.core.database import Base
from tomato_gateway.core.models_db import ShadowResult, TeamShadowPolicy, UsageRecord
from tomato_gateway.storage.repositories_db import ControlPlaneRepository
from tomato_gateway.workers.shadow_traffic import run_shadow_task, schedule_shadow_if_enabled


class FakeShadowService:
    provider_names = ("Provider A",)

    def __init__(self):
        self.payload = None

    def complete(self, payload, on_usage=None):
        self.payload = payload
        if on_usage:
            on_usage(
                "Provider A",
                payload["model"],
                {"prompt_tokens": 9, "completion_tokens": 4},
            )
        return {
            "choices": [
                {"message": {"role": "assistant", "content": "Contact alice@example.com"}}
            ]
        }


class ShadowTrafficTests(unittest.TestCase):
    def setUp(self):
        self.engine = create_engine("sqlite:///:memory:")
        Base.metadata.create_all(self.engine)
        self.factory = sessionmaker(bind=self.engine, expire_on_commit=False)
        self.session = self.factory()
        self.repo = ControlPlaneRepository(self.session)
        self.team = self.repo.create_team("shadow-team", budget_limit=0)
        self.api_key, _ = self.repo.create_api_key(self.team.id, "shadow-test")
        self.session.add(
            TeamShadowPolicy(
                team_id=self.team.id,
                enabled=True,
                candidate_model="candidate-model",
                sample_rate=1.0,
            )
        )
        self.session.commit()

    def tearDown(self):
        self.session.close()
        self.engine.dispose()

    def test_enabled_policy_schedules_background_shadow_task(self):
        tasks = BackgroundTasks()
        scheduled = schedule_shadow_if_enabled(
            self.session,
            tasks,
            trace_id="trace-one",
            team_id=self.team.id,
            api_key_id=self.api_key.id,
            source_model="source-model",
            payload={"model": "source-model", "messages": [], "stream": False},
            primary_response={
                "choices": [{"message": {"content": "same answer"}}]
            },
        )
        self.assertTrue(scheduled)
        self.assertEqual(len(tasks.tasks), 1)
        self.assertEqual(tasks.tasks[0].kwargs["candidate_model"], "candidate-model")

    def test_shadow_is_budget_independent_in_dev_and_redacts_recorded_outputs(self):
        fake = FakeShadowService()
        with (
            patch.dict("os.environ", {"USE_BUDGET": "false"}),
            patch("tomato_gateway.workers.shadow_traffic.SessionLocal", self.factory),
            patch("tomato_gateway.workers.shadow_traffic.shadow_service", fake),
        ):
            run_shadow_task(
                trace_id="trace-shadow",
                team_id=self.team.id,
                api_key_id=self.api_key.id,
                source_model="source-model",
                candidate_model="candidate-model",
                payload={
                    "model": "source-model",
                    "messages": [{"role": "user", "content": "Contact alice@example.com"}],
                    "max_tokens": 8,
                },
                primary_output="Contact alice@example.com",
            )

        row = self.session.query(ShadowResult).one()
        usage = self.session.query(UsageRecord).one()
        self.assertEqual(row.status, "completed")
        self.assertTrue(row.exact_match)
        self.assertNotIn("alice@example.com", row.primary_output)
        self.assertNotIn("alice@example.com", row.candidate_output)
        self.assertNotIn("alice@example.com", fake.payload["messages"][0]["content"])
        self.assertEqual(row.cost_inr, Decimal("0"))
        self.assertEqual(usage.prompt_tokens, 9)

    def test_same_model_and_streaming_requests_are_not_shadowed(self):
        policy = (
            self.session.query(TeamShadowPolicy)
            .filter(TeamShadowPolicy.team_id == self.team.id)
            .one()
        )
        policy.candidate_model = "source-model"
        self.session.commit()
        tasks = BackgroundTasks()

        self.assertFalse(
            schedule_shadow_if_enabled(
                self.session,
                tasks,
                trace_id="trace-same",
                team_id=self.team.id,
                api_key_id=self.api_key.id,
                source_model="source-model",
                payload={"stream": False},
                primary_response={},
            )
        )
        self.assertFalse(
            schedule_shadow_if_enabled(
                self.session,
                tasks,
                trace_id="trace-stream",
                team_id=self.team.id,
                api_key_id=self.api_key.id,
                source_model="source-model",
                payload={"stream": True},
                primary_response={},
            )
        )
        self.assertEqual(len(tasks.tasks), 0)


if __name__ == "__main__":
    unittest.main()
