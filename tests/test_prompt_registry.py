import unittest
from unittest.mock import patch

from fastapi import BackgroundTasks
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from tomato_gateway.core.database import Base
from tomato_gateway.core.models_db import EvaluationResult, UsageRecord
from tomato_gateway.api.prompt_registry import (
    DatasetCreate,
    EvalCaseInput,
    EvaluationRunInput,
    PromptCreate,
    PromptReference,
    PromptVersionCreate,
    activate_prompt_version,
    create_dataset,
    create_prompt,
    create_prompt_version,
    get_dataset,
    get_evaluation,
    get_prompt,
    list_prompt_versions,
    run_evaluation,
)
from tomato_gateway.storage.repositories_db import ControlPlaneRepository


class FakeEvalService:
    provider_names = ("Provider A",)

    def __init__(self):
        self.payloads = []

    def complete(self, payload, on_usage=None):
        self.payloads.append(payload)
        if on_usage:
            on_usage(
                "Provider A",
                payload["model"],
                {"prompt_tokens": 12, "completion_tokens": 3},
            )
        return {
            "choices": [
                {"message": {"role": "assistant", "content": "The answer is 42."}}
            ]
        }


class PromptRegistryTests(unittest.TestCase):
    def setUp(self):
        self.engine = create_engine("sqlite:///:memory:")
        Base.metadata.create_all(self.engine)
        self.factory = sessionmaker(bind=self.engine, expire_on_commit=False)
        self.session = self.factory()
        self.repo = ControlPlaneRepository(self.session)
        self.team = self.repo.create_team("prompt-registry", budget_limit=10)
        self.api_key, _ = self.repo.create_api_key(self.team.id, "registry-test")
        self.repo.set_model_pricing("Provider A", "unit-model", 10, 20)

    def tearDown(self):
        self.session.close()
        self.engine.dispose()

    def test_prompts_are_versioned_and_active_version_is_explicit(self):
        first = create_prompt(
            PromptCreate(
                name="refund-helper",
                messages=[{"role": "system", "content": "Answer briefly."}],
                change_note="Initial",
            ),
            response=type("Response", (), {"headers": {}})(),
            api_key=self.api_key,
            db=self.session,
        )
        second = create_prompt_version(
            "refund-helper",
            PromptVersionCreate(
                messages=[{"role": "system", "content": "Answer with evidence."}],
                change_note="Improve grounding",
            ),
            api_key=self.api_key,
            db=self.session,
        )

        self.assertEqual(first["active_version"], 1)
        self.assertEqual(second["version"], 2)
        self.assertFalse(second["active"])
        self.assertEqual(get_prompt("refund-helper", self.api_key, self.session)["active_version"], 1)
        self.assertEqual(len(list_prompt_versions("refund-helper", self.api_key, self.session)["data"]), 2)

        activated = activate_prompt_version(
            "refund-helper", 2, self.api_key, self.session
        )
        self.assertEqual(activated["active_version"], 2)
        self.assertEqual(get_prompt("refund-helper", self.api_key, self.session)["active_version"], 2)

    def test_dataset_input_and_expected_output_are_redacted_before_storage(self):
        body = DatasetCreate(
            name="support-cases",
            cases=[
                EvalCaseInput(
                    case_key="case-1",
                    inputs={"question": "Email alice@example.com"},
                    expected_output="Email alice@example.com",
                )
            ],
        )
        create_dataset(body, response=type("Response", (), {"headers": {}})(), api_key=self.api_key, db=self.session)
        result = get_dataset("support-cases", self.api_key, self.session)
        self.assertNotIn("alice@example.com", str(result))
        self.assertIn("[REDACTED_EMAIL]", str(result))

    def test_comparative_eval_runs_both_versions_across_models_and_accounts_usage(self):
        create_prompt(
            PromptCreate(
                name="answer",
                messages=[
                    {"role": "system", "content": "Answer the question."},
                    {"role": "user", "content": "{{question}}"},
                ],
            ),
            response=type("Response", (), {"headers": {}})(),
            api_key=self.api_key,
            db=self.session,
        )
        create_prompt_version(
            "answer",
            PromptVersionCreate(
                messages=[
                    {"role": "system", "content": "Answer accurately."},
                    {"role": "user", "content": "{{question}}"},
                ],
                activate=True,
            ),
            api_key=self.api_key,
            db=self.session,
        )
        create_dataset(
            DatasetCreate(
                name="qa",
                cases=[
                    EvalCaseInput(
                        case_key="meaning",
                        inputs={"question": "What is 6 times 7?"},
                        expected_output="The answer is 42.",
                    )
                ],
            ),
            response=type("Response", (), {"headers": {}})(),
            api_key=self.api_key,
            db=self.session,
        )
        service = FakeEvalService()
        request = EvaluationRunInput(
            dataset="qa",
            prompt_a=PromptReference(name="answer", version=1),
            prompt_b=PromptReference(name="answer", version=2),
            models=["unit-model"],
        )

        with patch("tomato_gateway.api.prompt_registry.eval_service", service), patch(
            "tomato_gateway.api.prompt_registry.SessionLocal", self.factory
        ):
            result = run_evaluation(request, self.api_key, self.session)
            tasks = BackgroundTasks()
            queued = run_evaluation(
                request,
                self.api_key,
                self.session,
                background_tasks=tasks,
                background=True,
            )
            self.assertEqual(queued.status_code, 202)
            task = tasks.tasks[0]
            task.func(*task.args, **task.kwargs)

        self.assertEqual(result["status"], "completed")
        self.assertEqual(len(result["results"]), 2)
        self.assertEqual({row["variant"] for row in result["results"]}, {"A", "B"})
        self.assertTrue(all(row["exact_match"] for row in result["results"]))
        self.assertEqual(len(service.payloads), 4)
        self.assertEqual(self.session.query(UsageRecord).count(), 4)
        self.assertEqual(self.session.query(EvaluationResult).count(), 4)
        background_run_id = tasks.tasks[0].args[0]
        background_result = get_evaluation(
            background_run_id, self.api_key, self.session
        )
        self.assertEqual(background_result["status"], "completed")
        self.assertEqual(len(background_result["results"]), 2)

        stored_run = get_evaluation(result["run_id"], self.api_key, self.session)
        self.assertEqual(stored_run["status"], "completed")
        self.assertEqual(stored_run["summary"][0]["evaluated"], 1)


if __name__ == "__main__":
    unittest.main()
