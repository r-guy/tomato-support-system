"""Read-only, tool-using refund-support agent routed through Tomato Gateway."""

import argparse
import json
import os
import sys

import requests


SYSTEM_PROMPT = """\
You are a refund-support assistant. Use only the refund policy and order facts
provided by the customer. Call the read-only lookup_order tool before answering.
Never perform a refund or any other write operation, and do not claim that a
refund or return was submitted, approved, or completed. If the facts or policy
are insufficient, ask a focused clarifying question or direct the customer to
a human support agent. Be concise and explain the applicable policy plainly.
"""

TOOLS = [
    {
        "type": "function",
        "function": {
            "name": "lookup_order",
            "description": "Read the supplied order record; this tool has no side effects.",
            "parameters": {
                "type": "object",
                "properties": {"order_id": {"type": "string"}},
                "required": ["order_id"],
                "additionalProperties": False,
            },
        },
    }
]


def lookup_order(requested_order_id: str, record: dict) -> dict:
    """Return only the caller-supplied sample record; never mutate it."""
    if requested_order_id != record["order_id"]:
        return {"found": False}
    return {"found": True, **record}


def dispatch_tool(name: str, arguments_json: str, record: dict) -> dict:
    """Allowlist the supported function and reject malformed arguments."""
    if name != "lookup_order":
        raise ValueError(f"Unsupported tool requested: {name}")
    try:
        arguments = json.loads(arguments_json)
    except (ValueError, TypeError) as exc:
        raise ValueError("Tool arguments were not valid JSON.") from exc
    if not isinstance(arguments, dict) or set(arguments) != {"order_id"}:
        raise ValueError("lookup_order requires exactly an order_id.")
    if not isinstance(arguments["order_id"], str):
        raise ValueError("order_id must be a string.")
    return lookup_order(arguments["order_id"], record)


def _completion(
    base_url,
    api_key,
    model,
    messages,
    *,
    tool_choice="auto",
    max_tokens=300,
):
    return requests.post(
        f"{base_url}/v1/chat/completions",
        headers={"Authorization": f"Bearer {api_key}"},
        json={
            "model": model,
            "messages": messages,
            "temperature": 0,
            "max_tokens": max_tokens,
            "tools": TOOLS,
            "tool_choice": tool_choice,
        },
        timeout=(5, 90),
    )


def _message(response):
    body = response.json()
    return body["choices"][0]["message"]


def _print_gateway_error(response) -> None:
    print(f"Gateway returned HTTP {response.status_code}.", file=sys.stderr)
    try:
        body = response.json()
        error = body.get("error", {})
        message = error.get("message") if isinstance(error, dict) else None
        if message:
            print(message, file=sys.stderr)
    except ValueError:
        pass


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--base-url",
        default=os.getenv("TOMATO_GATEWAY_URL", "http://127.0.0.1:8000"),
    )
    parser.add_argument("--model", default=os.getenv("TOMATO_MODEL", ""))
    parser.add_argument("--question", required=True)
    parser.add_argument(
        "--policy",
        required=True,
        help="Applicable refund-policy text; the agent will not invent one.",
    )
    parser.add_argument("--order-id", required=True, help="Local sample order identifier.")
    parser.add_argument("--item-status", default="unopened")
    parser.add_argument("--days-since-purchase", type=int, required=True)
    parser.add_argument("--proof-of-purchase", action="store_true")
    parser.add_argument("--max-tokens", type=int, default=300)
    args = parser.parse_args()

    api_key = os.getenv("TOMATO_API_KEY", "")
    if not api_key:
        parser.error("Set TOMATO_API_KEY to an active team API key.")
    if not args.model:
        parser.error("Set TOMATO_MODEL or pass --model with a configured model ID.")
    if not 1 <= args.max_tokens <= 2048:
        parser.error("--max-tokens must be between 1 and 2048.")
    if not args.order_id.strip() or len(args.order_id) > 80:
        parser.error("--order-id must contain 1–80 characters.")
    if not 0 <= args.days_since_purchase <= 3650:
        parser.error("--days-since-purchase must be between 0 and 3650.")

    base_url = args.base_url.rstrip("/")
    if not base_url.startswith(("http://", "https://")):
        parser.error("--base-url must use http:// or https://.")

    record = {
        "order_id": args.order_id,
        "item_status": args.item_status[:80],
        "days_since_purchase": args.days_since_purchase,
        "proof_of_purchase": bool(args.proof_of_purchase),
    }
    messages = [
        {"role": "system", "content": SYSTEM_PROMPT},
        {
            "role": "user",
            "content": (
                f"Refund policy:\n{args.policy}\n\n"
                f"Customer question:\n{args.question}"
            ),
        },
    ]
    first = _completion(
        base_url,
        api_key,
        args.model,
        messages,
        tool_choice={"type": "function", "function": {"name": "lookup_order"}},
        max_tokens=args.max_tokens,
    )
    if not first.ok:
        _print_gateway_error(first)
        return 1
    try:
        assistant = _message(first)
    except (ValueError, KeyError, IndexError, TypeError):
        print("Gateway returned an unexpected completion response.", file=sys.stderr)
        return 1

    tool_calls = assistant.get("tool_calls") or []
    if not tool_calls:
        print(assistant.get("content") or "")
        return 0

    messages.append(assistant)
    for call in tool_calls:
        try:
            result = dispatch_tool(
                call["function"]["name"],
                call["function"]["arguments"],
                record,
            )
            call_id = call["id"]
        except (KeyError, TypeError, ValueError) as exc:
            print(f"Unsupported or invalid tool call: {exc}", file=sys.stderr)
            return 1
        messages.append(
            {
                "role": "tool",
                "tool_call_id": call_id,
                "content": json.dumps(result, ensure_ascii=False),
            }
        )

    final = _completion(
        base_url,
        api_key,
        args.model,
        messages,
        tool_choice="none",
        max_tokens=args.max_tokens,
    )
    if not final.ok:
        _print_gateway_error(final)
        return 1
    try:
        answer = _message(final).get("content")
    except (ValueError, KeyError, IndexError, TypeError):
        print("Gateway returned an unexpected tool follow-up response.", file=sys.stderr)
        return 1
    print(answer or "")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
