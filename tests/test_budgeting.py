import unittest
import os
from decimal import Decimal
from unittest.mock import patch

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from tomato_gateway.billing.budgeting import (
    BudgetExceeded,
    PricingNotConfigured,
    release_reservation,
    reserve_budget,
    settle_reservation,
)
from tomato_gateway.core.database import Base
from tomato_gateway.core.models_db import BudgetReservation, Team, UsageRecord
from tomato_gateway.storage.repositories_db import ControlPlaneRepository


class BudgetingTests(unittest.TestCase):
    def setUp(self):
        self.budget_env = patch.dict(os.environ, {"USE_BUDGET": "true"})
        self.budget_env.start()
        self.engine = create_engine("sqlite:///:memory:")
        Base.metadata.create_all(self.engine)
        self.session = sessionmaker(bind=self.engine, expire_on_commit=False)()
        self.repo = ControlPlaneRepository(self.session)
        self.team = self.repo.create_team(
            "billing-test",
            budget_limit=Decimal("0.05"),
            rate_limit_per_minute=100,
        )
        self.api_key, _ = self.repo.create_api_key(self.team.id, "billing-test")
        self.repo.set_model_pricing("Provider A", "unit-model", 80, 160)
        self.repo.set_model_pricing("Provider B", "unit-model", 120, 250)
        self.payload = {
            "model": "unit-model",
            "messages": [{"role": "user", "content": "hello"}],
            "max_tokens": 5,
        }

    def tearDown(self):
        self.session.close()
        self.engine.dispose()
        self.budget_env.stop()

    def test_reserves_and_settles_provider_reported_usage_exactly_once(self):
        reservation = reserve_budget(
            self.session,
            self.api_key,
            dict(self.payload),
            ("Provider A", "Provider B"),
        )
        self.session.refresh(self.team)
        self.assertGreater(self.team.reserved_spend, Decimal("0"))

        settle_reservation(
            self.session,
            reservation.request_id,
            "Provider A",
            {"prompt_tokens": 10, "completion_tokens": 4, "total_tokens": 14},
        )
        settle_reservation(
            self.session,
            reservation.request_id,
            "Provider A",
            {"prompt_tokens": 10, "completion_tokens": 4},
        )

        self.session.refresh(self.team)
        usage = self.session.query(UsageRecord).one()
        stored_reservation = self.session.query(BudgetReservation).one()
        self.assertEqual(usage.prompt_tokens, 10)
        self.assertEqual(usage.completion_tokens, 4)
        self.assertEqual(usage.total_tokens, 14)
        self.assertEqual(usage.usage_source, "provider")
        self.assertEqual(usage.total_cost_inr, Decimal("0.00144000"))
        self.assertEqual(self.team.current_spend, Decimal("0.00144000"))
        self.assertEqual(self.team.reserved_spend, Decimal("0E-8"))
        self.assertEqual(stored_reservation.status, "settled")

    def test_insufficient_budget_is_rejected_before_provider_call(self):
        self.repo.set_team_budget(self.team.id, Decimal("0.00001"))
        with self.assertRaises(BudgetExceeded):
            reserve_budget(
                self.session,
                self.api_key,
                dict(self.payload),
                ("Provider A", "Provider B"),
            )
        self.assertEqual(self.session.query(BudgetReservation).count(), 0)
        self.session.refresh(self.team)
        self.assertEqual(self.team.reserved_spend, Decimal("0E-8"))

    def test_missing_route_pricing_fails_closed(self):
        with self.assertRaises(PricingNotConfigured):
            reserve_budget(
                self.session,
                self.api_key,
                dict(self.payload),
                ("Provider A", "Provider B", "Provider C"),
            )
        self.assertEqual(self.session.query(BudgetReservation).count(), 0)

    def test_stream_requests_usage_and_fallback_settles_reserved_max(self):
        payload = {**self.payload, "stream": True}
        reservation = reserve_budget(
            self.session,
            self.api_key,
            payload,
            ("Provider A", "Provider B"),
        )
        self.assertTrue(payload["stream_options"]["include_usage"])

        settle_reservation(self.session, reservation.request_id, "Provider A", None)

        usage = self.session.query(UsageRecord).one()
        self.session.refresh(self.team)
        self.assertEqual(usage.usage_source, "reserved_max")
        self.assertEqual(usage.total_cost_inr, reservation.reserved_amount_inr)
        self.assertEqual(self.team.reserved_spend, Decimal("0E-8"))

    def test_failed_upstream_releases_budget_reservation(self):
        reservation = reserve_budget(
            self.session,
            self.api_key,
            dict(self.payload),
            ("Provider A", "Provider B"),
        )
        release_reservation(self.session, reservation.request_id)

        self.session.refresh(self.team)
        stored_reservation = self.session.query(BudgetReservation).one()
        self.assertEqual(self.team.reserved_spend, Decimal("0E-8"))
        self.assertEqual(stored_reservation.status, "released")
        self.assertEqual(self.session.query(UsageRecord).count(), 0)

    def test_additional_input_tokens_increase_repair_reservation(self):
        baseline = reserve_budget(
            self.session,
            self.api_key,
            dict(self.payload),
            ("Provider A", "Provider B"),
        )
        baseline_row = (
            self.session.query(BudgetReservation)
            .filter(BudgetReservation.request_id == baseline.request_id)
            .one()
        )
        self.session.rollback()
        reserve_budget(
            self.session,
            self.api_key,
            dict(self.payload),
            ("Provider A", "Provider B"),
            request_id="repair-budget",
            additional_input_tokens=100,
        )
        repair_row = (
            self.session.query(BudgetReservation)
            .filter(BudgetReservation.request_id == "repair-budget")
            .one()
        )
        self.assertEqual(
            repair_row.estimated_input_tokens,
            baseline_row.estimated_input_tokens + 100,
        )
        self.assertGreater(repair_row.reserved_input_inr, baseline_row.reserved_input_inr)

    def test_budget_disabled_allows_unpriced_calls_without_charging_team(self):
        self.repo.set_team_budget(self.team.id, Decimal("0"))
        with patch.dict(os.environ, {"USE_BUDGET": "false"}):
            reservation = reserve_budget(
                self.session,
                self.api_key,
                dict(self.payload),
                ("Provider Free",),
            )
            settle_reservation(
                self.session,
                reservation.request_id,
                "Provider Free",
                {"prompt_tokens": 10, "completion_tokens": 4},
            )

        self.session.refresh(self.team)
        usage = self.session.query(UsageRecord).one()
        stored_reservation = self.session.query(BudgetReservation).one()
        self.assertEqual(reservation.reserved_amount_inr, Decimal("0"))
        self.assertEqual(self.team.current_spend, Decimal("0"))
        self.assertEqual(self.team.reserved_spend, Decimal("0"))
        self.assertEqual(usage.prompt_tokens, 10)
        self.assertEqual(usage.completion_tokens, 4)
        self.assertEqual(usage.total_cost_inr, Decimal("0"))
        self.assertEqual(stored_reservation.status, "settled")


if __name__ == "__main__":
    unittest.main()
