"""Administrative CLI for creating teams and issuing/revoking gateway keys."""

import argparse
from decimal import Decimal

from sqlalchemy import func

from .core.database import DATABASE_URL, SessionLocal, create_schema
from .core.models_db import Team, UsageRecord
from .storage.repositories_db import ControlPlaneRepository


def main() -> None:
    parser = argparse.ArgumentParser(description="Tomato gateway control-plane administration")
    commands = parser.add_subparsers(dest="command", required=True)

    create_team = commands.add_parser("create-team")
    create_team.add_argument("--name", required=True)
    create_team.add_argument("--budget-limit", type=float, default=1000.0)
    create_team.add_argument("--rate-limit-per-minute", type=int)

    create_key = commands.add_parser("create-key")
    create_key.add_argument("--team-id", type=int, required=True)
    create_key.add_argument("--name", required=True)
    create_key.add_argument("--rate-limit-per-minute", type=int)

    revoke_key = commands.add_parser("revoke-key")
    revoke_key.add_argument("--key-id", type=int, required=True)

    set_budget = commands.add_parser("set-budget")
    set_budget.add_argument("--team-id", type=int, required=True)
    set_budget.add_argument("--budget-inr", type=Decimal, required=True)

    set_price = commands.add_parser("set-price")
    set_price.add_argument("--provider", choices=("Provider A", "Provider B"), required=True)
    set_price.add_argument("--model", required=True)
    set_price.add_argument("--input-inr-per-million", type=Decimal, required=True)
    set_price.add_argument("--output-inr-per-million", type=Decimal, required=True)

    usage_report = commands.add_parser("usage")
    usage_report.add_argument("--team-id", type=int, required=True)

    cache_policy = commands.add_parser("set-cache-policy")
    cache_policy.add_argument("--team-id", type=int, required=True)
    cache_toggle = cache_policy.add_mutually_exclusive_group(required=True)
    cache_toggle.add_argument("--enable", dest="enabled", action="store_true")
    cache_toggle.add_argument("--disable", dest="enabled", action="store_false")
    cache_policy.add_argument("--similarity-threshold", type=float, default=0.92)
    cache_policy.add_argument("--ttl-seconds", type=int, default=3600)

    pii_policy = commands.add_parser("set-pii-redaction")
    pii_policy.add_argument("--team-id", type=int, required=True)
    pii_toggle = pii_policy.add_mutually_exclusive_group(required=True)
    pii_toggle.add_argument("--enable", dest="enabled", action="store_true")
    pii_toggle.add_argument("--disable", dest="enabled", action="store_false")

    blocked_topics = commands.add_parser("set-blocked-topics")
    blocked_topics.add_argument("--team-id", type=int, required=True)
    blocked_topics.add_argument(
        "--topic",
        action="append",
        default=[],
        help="Literal phrase to block; repeat to configure multiple phrases.",
    )
    blocked_topics.add_argument(
        "--clear",
        action="store_true",
        help="Remove all blocked-topic phrases for the team.",
    )

    args = parser.parse_args()
    if DATABASE_URL.startswith("sqlite"):
        create_schema()

    db = SessionLocal()
    try:
        repo = ControlPlaneRepository(db)
        if args.command == "create-team":
            team = repo.create_team(
                args.name,
                budget_limit=args.budget_limit,
                rate_limit_per_minute=args.rate_limit_per_minute,
            )
            print(f"Created team id={team.id} name={team.name!r}")
        elif args.command == "create-key":
            api_key, raw_key = repo.create_api_key(
                args.team_id,
                args.name,
                rate_limit_per_minute=args.rate_limit_per_minute,
            )
            print(f"Created API key id={api_key.id} prefix={api_key.key_prefix}")
            print(f"Copy this key now; it cannot be retrieved later: {raw_key}")
        elif args.command == "revoke-key":
            if not repo.revoke_api_key(args.key_id):
                parser.error(f"API key id={args.key_id} does not exist.")
            print(f"Revoked API key id={args.key_id}")
        elif args.command == "set-budget":
            team = repo.set_team_budget(args.team_id, args.budget_inr)
            print(
                f"Updated team {team.id} budget to INR {team.budget_limit}; "
                f"spent INR {team.current_spend}, reserved INR {team.reserved_spend}"
            )
        elif args.command == "set-price":
            pricing = repo.set_model_pricing(
                args.provider,
                args.model,
                args.input_inr_per_million,
                args.output_inr_per_million,
            )
            print(
                f"Saved {pricing.provider_name}/{pricing.model_name}: "
                f"input INR {pricing.input_inr_per_million}/1M, "
                f"output INR {pricing.output_inr_per_million}/1M"
            )
        elif args.command == "usage":
            team = db.query(Team).filter(Team.id == args.team_id).one_or_none()
            if team is None:
                parser.error(f"Team id={args.team_id} does not exist.")
            totals = (
                db.query(
                    func.coalesce(func.sum(UsageRecord.prompt_tokens), 0),
                    func.coalesce(func.sum(UsageRecord.completion_tokens), 0),
                    func.coalesce(func.sum(UsageRecord.total_cost_inr), 0),
                    func.count(UsageRecord.request_id),
                )
                .filter(UsageRecord.team_id == team.id)
                .one()
            )
            print(
                f"Team {team.id} ({team.name}): "
                f"spent INR {team.current_spend} / INR {team.budget_limit}; "
                f"reserved INR {team.reserved_spend}; "
                f"requests={totals[3]}, prompt_tokens={totals[0]}, "
                f"completion_tokens={totals[1]}, ledger_cost=₹{totals[2]}"
            )
        elif args.command == "set-cache-policy":
            repo.set_semantic_cache_policy(
                args.team_id,
                enabled=args.enabled,
                similarity_threshold=args.similarity_threshold,
                ttl_seconds=args.ttl_seconds,
            )
            enabled, threshold, ttl = repo.get_semantic_cache_policy(args.team_id)
            print(
                f"Team {args.team_id} semantic cache enabled={enabled}, "
                f"similarity_threshold={threshold}, ttl_seconds={ttl}"
            )
        elif args.command == "set-pii-redaction":
            repo.set_pii_redaction(args.team_id, args.enabled)
            enabled, _ = repo.get_guardrail_settings(args.team_id)
            print(f"Team {args.team_id} PII redaction enabled={enabled}")
        elif args.command == "set-blocked-topics":
            if args.clear and args.topic:
                parser.error("Use --clear or --topic, not both.")
            if not args.clear and not args.topic:
                parser.error("Provide at least one --topic or use --clear.")
            repo.set_blocked_topics(args.team_id, [] if args.clear else args.topic)
            _, topics = repo.get_guardrail_settings(args.team_id)
            print(f"Team {args.team_id} has {len(topics)} blocked-topic phrase(s).")
    finally:
        db.close()


if __name__ == "__main__":
    main()
