"""Bounded, localhost-only load probe for Tomato Gateway chat completions."""

import argparse
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
import ipaddress
import json
import math
import os
import statistics
import time
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import Request, urlopen


MAX_REQUESTS = 200
MAX_WORKERS = 50


def percentile(values: list[float], value: float) -> float | None:
    if not values:
        return None
    ordered = sorted(values)
    position = (len(ordered) - 1) * value
    lower = math.floor(position)
    upper = min(lower + 1, len(ordered) - 1)
    fraction = position - lower
    return round(ordered[lower] + (ordered[upper] - ordered[lower]) * fraction, 2)


def validate_loopback_url(url: str) -> str:
    parsed = urlsplit(url)
    if parsed.scheme not in {"http", "https"} or not parsed.hostname:
        raise ValueError("Target must be an http(s) URL with a loopback IP address.")
    try:
        address = ipaddress.ip_address(parsed.hostname)
    except ValueError as exc:
        raise ValueError("Target hostname must be a loopback IP (localhost names are not accepted).") from exc
    if not address.is_loopback:
        raise ValueError("Load probes are restricted to loopback addresses.")
    if parsed.path not in {"", "/"} or parsed.query or parsed.fragment:
        raise ValueError("Pass only the gateway base URL, without a path, query, or fragment.")
    return url.rstrip("/") + "/v1/chat/completions"


def send_one(
    url: str,
    api_key: str,
    model: str,
    index: int,
    timeout: float,
    stream: bool = False,
) -> dict:
    payload = {
        "model": model,
        "messages": [
            {"role": "user", "content": f"Gateway load probe {index}. Reply with OK only."}
        ],
        "temperature": 0,
        "max_tokens": 8,
        "stream": stream,
    }
    request = Request(
        url,
        data=json.dumps(payload).encode("utf-8"),
        headers={
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json",
        },
        method="POST",
    )
    started = time.perf_counter()
    try:
        with urlopen(request, timeout=timeout) as response:
            response.read()
            status_code = response.status
    except HTTPError as exc:
        status_code = exc.code
        exc.read()
    except (URLError, TimeoutError, OSError):
        status_code = 0
    return {
        "status": status_code,
        "latency_ms": (time.perf_counter() - started) * 1000,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--base-url",
        default=os.getenv("TOMATO_GATEWAY_URL", "http://127.0.0.1:8000"),
    )
    parser.add_argument("--model", default=os.getenv("TOMATO_MODEL", ""))
    parser.add_argument("--requests", type=int, default=10)
    parser.add_argument("--workers", type=int, default=2)
    parser.add_argument(
        "--stream",
        action="store_true",
        help="Exercise SSE responses; use --requests 50 --workers 50 for the acceptance probe.",
    )
    parser.add_argument("--timeout", type=float, default=90)
    parser.add_argument(
        "--confirm-billable",
        action="store_true",
        help="Required: completion requests may incur provider charges and team-budget spend.",
    )
    args = parser.parse_args()

    try:
        endpoint = validate_loopback_url(args.base_url)
    except ValueError as exc:
        parser.error(str(exc))
    api_key = os.getenv("TOMATO_API_KEY", "")
    if not api_key:
        parser.error("Set TOMATO_API_KEY to an active team API key.")
    if not args.model:
        parser.error("Set TOMATO_MODEL or pass --model with a configured model ID.")
    if not args.confirm_billable:
        parser.error("Pass --confirm-billable after reviewing the provider and team-budget costs.")
    if not 1 <= args.requests <= MAX_REQUESTS:
        parser.error(f"--requests must be between 1 and {MAX_REQUESTS}.")
    if not 1 <= args.workers <= min(MAX_WORKERS, args.requests):
        parser.error(f"--workers must be between 1 and {min(MAX_WORKERS, args.requests)}.")
    if not 1 <= args.timeout <= 120:
        parser.error("--timeout must be between 1 and 120 seconds.")

    started_at = datetime.now(timezone.utc)
    started = time.perf_counter()
    with ThreadPoolExecutor(max_workers=args.workers) as pool:
        results = list(
            pool.map(
                lambda index: send_one(
                    endpoint, api_key, args.model, index, args.timeout, stream=args.stream
                ),
                range(1, args.requests + 1),
            )
        )
    elapsed = time.perf_counter() - started

    statuses = Counter(str(item["status"]) for item in results)
    latencies = [item["latency_ms"] for item in results]
    report = {
        "target": endpoint,
        "started_at": started_at.isoformat(),
        "requests": len(results),
        "workers": args.workers,
        "mode": "stream" if args.stream else "completion",
        "elapsed_seconds": round(elapsed, 3),
        "requests_per_second": round(len(results) / elapsed, 3) if elapsed else None,
        "status_counts": dict(sorted(statuses.items())),
        "latency_ms": {
            "min": round(min(latencies), 2) if latencies else None,
            "mean": round(statistics.fmean(latencies), 2) if latencies else None,
            "p50": percentile(latencies, 0.50),
            "p95": percentile(latencies, 0.95),
            "max": round(max(latencies), 2) if latencies else None,
        },
    }
    print(json.dumps(report, indent=2))
    return 0 if all(item["status"] == 200 for item in results) else 1


if __name__ == "__main__":
    raise SystemExit(main())
