# Tomato AI Gateway (Stages 1–10)

The runnable FastAPI app is exposed as `main:app`:

```powershell
uvicorn main:app --reload
```

Application code is grouped under `tomato_gateway/` by responsibility (`api`,
`core`, `providers`, `security`, `billing`, `storage`, `telemetry`, and
`workers`). Repository layout details are in [`ARCHITECTURE.md`](ARCHITECTURE.md).

Configure one or both OpenAI-compatible upstreams before sending completion
requests. `*_URL` accepts the full `/v1/chat/completions` URL (or a `/v1`
endpoint); `*_BASE_URL` accepts a provider API base URL.
Copy `.env.example` to `.env.local` for local setup. Model IDs are not secrets
and may be included in `.env.example`; provider API keys belong only in the
ignored `.env.local` or a secret manager. The `TOMATO_MODEL` example is used by
the reference agent; normal gateway clients still send `model` in each request.

## Submission status

| Checklist item | Status |
| --- | --- |
| Public source repository | Public; `.env.local` is ignored and not tracked. A high-confidence scan of tracked content and reachable history found no credential matches at the last audit. |
| Local setup and `.env.example` | Documented below; `.env.example` contains blank provider keys. |
| Test logins | No shared or seeded credentials. Create local admin/API credentials using the instructions below. |
| Automated tests | `python -m unittest discover -s tests -v` passes locally; provider calls in the suite are mocked. |
| Feature implementation | Gateway, controls, guardrails, cache, prompt/eval APIs, admin UI, shadow traffic, and read-only refund tool are implemented. |
| External acceptance checks | Two independent live providers and the 50-concurrent-stream run have not been verified. The stream run may incur provider charges. |
| Public deployment | [Live API docs](https://tomato-support-system.vercel.app/docs) and `/health` responded without authentication. The deployed `/` previously returned 404; local code now redirects `/` to `/docs`, so redeploy before sharing the root URL. |

```powershell
$env:PROVIDER_A_BASE_URL = "https://provider-a.example"
$env:PROVIDER_A_API_KEY = "..."
$env:PROVIDER_B_BASE_URL = "https://provider-b.example"
$env:PROVIDER_B_API_KEY = "..."
```

Provider API keys are optional for local or unauthenticated upstreams. If no
provider URL is configured, completion requests return 503 rather than calling
a placeholder host.

Requests alternate between configured providers. On 429, 5xx, connection
errors, or timeouts, the gateway retries with exponential backoff and then
falls back to the other available provider. Each provider has an independent
circuit breaker. Streaming requests pass through the upstream SSE body; if a
stream fails after bytes have been sent, the gateway sends an SSE error event
and closes the stream (it cannot safely switch providers mid-response).

The `X-Tomato-Chaos: true` hook deliberately fails the selected primary and
exercises fallback. It is disabled by default; enable it only in a controlled
environment:

```powershell
$env:TOMATO_CHAOS_ENABLED = "true"
```

Tuning options: `TOMATO_MAX_ATTEMPTS` (default 3),
`TOMATO_RETRY_BASE_DELAY` seconds (default 0.25),
`TOMATO_TIMEOUT_CONNECT` seconds (default 3.05),
`TOMATO_TIMEOUT_READ` seconds (default 60),
`TOMATO_CIRCUIT_FAILURE_THRESHOLD` (default 5), and
`TOMATO_CIRCUIT_RECOVERY_SECONDS` (default 30).

Run the offline unit tests with:

```powershell
python -m unittest discover -s tests -v
```

## Stage 4: Control plane authentication and rate limits

The chat-completions route now requires an active team API key, supplied as
`Authorization: Bearer <key>` (or `X-API-Key`). `/health` remains public.
Keys are generated with high entropy; only their SHA-256 hashes are stored.
The raw key is printed once by the admin command, so copy it to a secret store.

For local development, SQLite is selected by default and the schema is created
on app startup. For Postgres, set `DATABASE_URL` and apply the checked-in
Alembic migration before starting the gateway:

```powershell
$env:DATABASE_URL = "postgresql://user:password@host/database"
python -m alembic upgrade head
uvicorn main:app --reload
```

Create a team and key from the repository root:

```powershell
python -m tomato_gateway.admin create-team --name support --rate-limit-per-minute 120
python -m tomato_gateway.admin create-key --team-id 1 --name support-service --rate-limit-per-minute 60
python -m tomato_gateway.admin revoke-key --key-id 1
```

### Local test logins

There are no committed or shared test credentials. For an isolated local
SQLite test database, create a team and issue a key (the raw API key is printed
once and must be kept out of source control):

```powershell
$env:DATABASE_URL = "sqlite:///./tomato_control_plane.db"
$env:USE_BUDGET = "false"
$env:TOMATO_ADMIN_TOKEN = & .\.venv\Scripts\python.exe -c "import secrets; print(secrets.token_urlsafe(32))"
python -m tomato_gateway.admin create-team --name local-review --budget-limit 500 --rate-limit-per-minute 60
python -m tomato_gateway.admin create-key --team-id <team-id> --name local-review-key
```

Replace `<team-id>` with the ID printed by `create-team`. Start the gateway in
the same PowerShell session so it inherits these environment variables. Use the
one-time team key as `Authorization: Bearer <key>` for gateway APIs. For
`/admin`, the Basic Auth username is `admin` and the password is the generated
`TOMATO_ADMIN_TOKEN`. There is no default admin password. For deployed testing,
configure a separate admin token and create a disposable test team/key in the
deployment database; do not reuse production credentials.

A key-specific limit overrides the team's `rate_limit_per_minute` policy;
otherwise the team policy or `DEFAULT_RATE_LIMIT_PER_MINUTE` (default 60) is
used. Limits use an atomic, database-backed fixed-minute counter, so separate
gateway workers share the same quota. Exceeded requests return HTTP 429 with a
`Retry-After` header.

## Stage 5: Budgets and usage accounting

Team budgets are denominated in INR (₹). Before sending an upstream request,
the gateway reserves its worst-case cost against the team's remaining budget;
the reservation includes the completion-token cap and a conservative prompt
token bound. This makes concurrent budget checks atomic. Requests that cannot
fit the remaining budget return HTTP 429. After a response, reported provider
token counts are recorded with per-provider/model rates and the reservation is
settled to actual cost.

`USE_BUDGET` controls INR budget enforcement. It defaults to `true` (fail
closed); set `USE_BUDGET=false` for local development using provider free
quota. In that mode the gateway still records provider token usage but records
zero INR spend and does not require pricing rows. Set `USE_BUDGET=true` in
production. Budget limits remain per-team database settings; for example, set
the production team's limit to ₹500 with
`python -m tomato_gateway.admin set-budget --team-id 1 --budget-inr 500`.

Set prices using the provider's exact model ID and its published INR price per
million input/output tokens. Configure a price for every enabled provider route
that may receive the model (including fallbacks); the gateway fails closed with
503 when pricing is missing rather than treating an unpriced request as free.
For example:

```powershell
python -m tomato_gateway.admin set-price --provider "Provider A" --model <model-id> --input-inr-per-million <input-rate> --output-inr-per-million <output-rate>
python -m tomato_gateway.admin set-price --provider "Provider B" --model <model-id> --input-inr-per-million <input-rate> --output-inr-per-million <output-rate>
python -m tomato_gateway.admin set-budget --team-id 1 --budget-inr 1000
python -m tomato_gateway.admin usage --team-id 1
```

The gateway adds a default `max_tokens` cap of 1024 when the request omits one;
`TOMATO_DEFAULT_MAX_TOKENS` changes that default, and
`TOMATO_MAX_COMPLETION_TOKENS` (default 8192) is the accepted upper bound.
Streaming requests ask for `stream_options.include_usage`. When an upstream
does not return usage counts, the ledger records the conservative reservation
as `reserved_max` rather than claiming it was provider-reported usage.

## Stage 6: Kafka traces

The gateway now emits one privacy-minimized structured trace per HTTP request
to Kafka using a bounded background queue. Traces include a generated request
ID, route/status/latency, team and key IDs when authenticated, provider/model,
token counts, INR cost, and a sanitized error category. Prompt/response bodies,
API keys, authorization headers, and query strings are never included.

Configure a Kafka broker before starting the gateway:

```powershell
$env:KAFKA_BOOTSTRAP_SERVERS = "broker.example:9092"
$env:TOMATO_TRACE_TOPIC = "tomato-traces"
```

For secured Kafka, also set `KAFKA_SECURITY_PROTOCOL`, and the appropriate
`KAFKA_SASL_MECHANISM`, `KAFKA_SASL_USERNAME`, `KAFKA_SASL_PASSWORD`, or
`KAFKA_SSL_CAFILE`. The consumer validates and idempotently stores events in
Postgres:

```powershell
python -m tomato_gateway.telemetry.trace_consumer
```

Run one or more consumers independently from the gateway. If
`KAFKA_BOOTSTRAP_SERVERS` is unset, Kafka publishing is disabled. A full
publisher queue drops events and logs the dropped event ID; it never blocks
chat responses waiting for Kafka.

## Stage 7: Per-team semantic cache

Semantic caching is **off by default**. An administrator must explicitly enable
it for a team. When enabled, eligible deterministic, non-streaming requests
store prompt/response data in Postgres (and optionally Redis), so enable it only
for teams whose data-retention policy allows this. Entries are team/model
scoped and expire by TTL. Semantic matching compares only the final user turn;
system/developer prompts and prior conversation turns must match exactly.
Requests with sampling enabled, tools, or streaming bypass the cache. A cache
hit has zero model-token usage and does not reserve or spend the team's LLM
budget.

Enable the optional Redis exact-response layer by setting `REDIS_URL`. To use
semantic matching, enable the Neon AI Gateway on the same Neon branch and set
`NEON_AI_GATEWAY_BASE_URL` and `NEON_AI_GATEWAY_TOKEN`; the default embedding
model is `qwen3-embedding-0-6b` with 1024 dimensions. Without Redis and
embedding credentials, the Postgres exact-match cache remains available.

Opt a team in and configure its similarity threshold (0–1) and TTL (maximum
30 days):

```powershell
python -m tomato_gateway.admin set-cache-policy --team-id 1 --enable --similarity-threshold 0.92 --ttl-seconds 3600
python -m tomato_gateway.admin set-cache-policy --team-id 1 --disable
```

Changing the threshold or TTL does not alter budgets or provider pricing.

## Stage 8: Guardrails and safety

PII redaction is enabled by default for every team (including teams without an
explicit guardrail row). The gateway redacts email addresses, Indian mobile
numbers, Aadhaar numbers, and PAN identifiers in message input before it reaches
the provider, and in model output before it reaches the client or semantic
cache. Streaming text is screened across SSE delta boundaries; the gateway
holds a short tail so an identifier split between chunks cannot leak.
Disabling redaction is an explicit team-level opt-out and means the gateway
will send unredacted message text upstream and may persist it if that team also
enables semantic caching.

Configure per-team guardrails from the admin CLI:

```powershell
python -m tomato_gateway.admin set-pii-redaction --team-id 1 --enable
python -m tomato_gateway.admin set-blocked-topics --team-id 1 --topic "internal refund override" --topic "restricted subject"
python -m tomato_gateway.admin set-blocked-topics --team-id 1 --clear
```

Blocked topics are administrator-configured **literal phrases**, matched
case-insensitively in request message text before a provider call. Matching
requests are rejected. If a non-streaming provider output contains a blocked
phrase, it is withheld; for streams, the gateway emits a generic SSE policy
error and closes the stream. This phrase list is a deterministic filter, not a
semantic classifier.

For JSON Schema output validation, send the OpenAI-compatible
`response_format.type = "json_schema"` object and its `json_schema.schema`.
Schemas are checked before provider calls. If the first response is invalid,
the gateway makes at most one repair attempt; it reserves budget for that
possible second call up front and accounts for both attempts independently.
Invalid output after repair is withheld with HTTP 502. JSON Schema validation
with streaming is rejected because a stream cannot be validated before
releasing its output. PII redaction and blocked-topic screening still apply to
ordinary streamed responses.

## Stage 9: Prompt registry and comparative evaluations

The authenticated Prompt Registry API is scoped to the caller's team API key.
Prompt versions are immutable; creating a new version does not activate it
unless requested. Prompt and evaluation-dataset text is PII-redacted before it
is stored. Prompt templates use `{{variable_name}}` substitutions.

Create a prompt and its active version:

```powershell
$headers = @{ Authorization = "Bearer <team-api-key>"; "Content-Type" = "application/json" }
$prompt = @{
  name = "refund-helper"
  description = "Refund support prompt"
  messages = @(
    @{ role = "system"; content = "Answer as a concise support agent." },
    @{ role = "user"; content = "{{question}}" }
  )
  change_note = "Initial version"
} | ConvertTo-Json -Depth 10
Invoke-RestMethod -Method Post -Uri "http://127.0.0.1:8000/v1/prompts" -Headers $headers -Body $prompt
```

Add a version with `POST /v1/prompts/{name}/versions` and explicitly activate
one with `POST /v1/prompts/{name}/activate/{version}`. Read prompt versions from
`GET /v1/prompts/{name}/versions`.

Create an evaluation dataset with `POST /v1/eval-datasets`:

```json
{
  "name": "refund-cases",
  "cases": [
    {
      "case_key": "eligibility",
      "inputs": { "question": "Can I return an unopened item?" },
      "expected_output": "Yes, unopened items can be returned."
    }
  ]
}
```

Compare two versions across one or more configured model IDs using
`POST /v1/evals/run`:

```json
{
  "dataset": "refund-cases",
  "prompt_a": { "name": "refund-helper", "version": 1 },
  "prompt_b": { "name": "refund-helper", "version": 2 },
  "models": ["<configured-model-id>"],
  "max_cases": 5,
  "max_tokens": 256
}
```

Runs are capped at 20 completion calls. By default they are synchronous; use
`POST /v1/evals/run?background=true` to queue a process-local background run.
That responds with HTTP 202 and a run ID; poll `GET /v1/evals/{run_id}` until
the status is `completed`, `partial`, or `failed`. Every model call reserves and
settles the team's normal INR budget and usage ledger; exact-match scores are
reported only when a dataset case supplies `expected_output`. Results, redacted
outputs, latency, token usage, and costs are stored. Missing model pricing fails
closed for that call. Background execution is best-effort within the gateway
process; use a durable worker/queue for production workloads.

## Stage 10: Reference agent, dashboard, and operational readiness

### Reference refund-support agent

`examples/refund_agent.py` demonstrates a tool-using support turn through the
authenticated gateway. It offers an allowlisted, read-only `lookup_order`
function using the supplied sample order facts, then returns the tool result to
the model. It has no refund-submission tool and cannot approve or execute a
refund. Configure a model and key, then run:

```powershell
$env:TOMATO_API_KEY = "<team-api-key>"
$env:TOMATO_MODEL = "<configured-model-id>"
python examples/refund_agent.py `
  --order-id ORD-100 `
  --days-since-purchase 12 `
  --proof-of-purchase `
  --policy "Unopened items may be returned within 30 days with proof of purchase." `
  --question "Can I return this item?"
```

The request uses the normal gateway authentication, rate limiting, safety
filters, provider routing, pricing, and budget accounting. Avoid putting
unnecessary customer information in example prompts.

### Observability summary API

The read-only `GET /v1/admin/observability/summary` endpoint returns
interpolated p50/p95 latency, request error counts/rates, semantic-cache hit
counts/rates for persisted `/v1/chat/completions` traces, and period spend,
request counts, tokens, budget limit, and current/reserved spend by team. It is
protected by a separate administrator secret, not a team API key. Configure a
strong secret in the deployment's secret manager:

```powershell
$env:TOMATO_ADMIN_TOKEN = "<long-random-admin-secret>"
```

Query the last 24 hours or a bounded window (1–720 hours), optionally filtered
to one team:

```powershell
$headers = @{ "X-Tomato-Admin-Token" = $env:TOMATO_ADMIN_TOKEN }
Invoke-RestMethod `
  -Uri "http://127.0.0.1:8000/v1/admin/observability/summary?since_hours=24" `
  -Headers $headers
Invoke-RestMethod `
  -Uri "http://127.0.0.1:8000/v1/admin/observability/summary?since_hours=168&team_id=1" `
  -Headers $headers
```

Dashboard trace latency requires Kafka publishing and a running trace consumer
so events are persisted to Postgres. Period spend comes from settled usage
records; `current_spend_inr` is the team's budget-ledger total, not just the
selected reporting window. With no `TOMATO_ADMIN_TOKEN`, dashboard access
returns HTTP 503; an absent or incorrect token returns HTTP 401.

### Admin UI

The internal control-plane UI is at `GET /admin`, protected with HTTP Basic
authentication: username `admin`, password equal to `TOMATO_ADMIN_TOKEN`.
It supports team creation, one-time API-key issuance/revocation, team budgets
and rate limits, PII/blocked-topic policies, semantic-cache settings, and
per-team shadow policies. It also sets each team's concrete model for requests
that send `"model": "auto"`; auto requests without a configured team model
return `400 auto_model_not_configured`. Responses are marked `no-store`; newly
issued raw API keys are shown once and are not persisted. Do not expose this UI
without TLS and a strong admin token.

### Shadow traffic

Shadowing is off by default. From `/admin`, enable it for a team, choose a
candidate model, and set a sample rate. Successful non-streaming completions
are copied to the candidate asynchronously after the primary response. The
candidate cannot change the user response; streams are skipped, and tool-call
outputs are recorded only—they are never executed. Candidate prompts are
PII-redacted and stored candidate/primary outputs are redacted and screened
against the team's blocked topics.

Shadow calls consume normal provider quota. With `USE_BUDGET=true`, they reserve
and settle against the team's budget, and require exact pricing for the
candidate model on every provider route that may receive it. Budget or pricing
failures skip the shadow call without affecting the primary request. Recent
comparison status, latency, cost, and exact-match results appear in the admin
UI. The in-process background task is best-effort, not a durable queue.

### Bounded load probe

`scripts/load_test.py` is a small, finite completion/stream probe for a local gateway.
It only accepts loopback IP addresses, caps a run at 200 calls and 50 workers,
and requires an explicit billable-call acknowledgement. Completion requests
may incur real provider charges and consume the selected team's budget.
Configure a low-cost model, adequate budget, and a test API key before running:

```powershell
$env:TOMATO_API_KEY = "<test-team-api-key>"
$env:TOMATO_MODEL = "<configured-model-id>"
python scripts/load_test.py --requests 20 --workers 4 --confirm-billable
```

For the acceptance stream-concurrency run, first verify the selected team's
remaining budget and the model/provider pricing, then explicitly acknowledge
the billable calls:

```powershell
python scripts/load_test.py --requests 50 --workers 50 --stream --confirm-billable
```

The report contains request status counts, throughput, and p50/p95 latency;
response bodies and credentials are not printed. Runs with any non-200 result
exit with status 1. This is a bounded smoke/load probe, not a capacity claim:
run it against a disposable/staging team and review provider costs and budget
before increasing the request count.

### API reference and deployment checklist

FastAPI publishes the machine-readable OpenAPI contract at `/openapi.json` and
interactive documentation at `/docs`. The main routes are:

| Route | Authentication | Purpose |
| --- | --- | --- |
| `GET /` | None | Redirect to interactive API docs |
| `GET /health` | None | Process health |
| `GET /docs` | None | Interactive OpenAPI docs |
| `GET /admin` | HTTP Basic (`admin` / `TOMATO_ADMIN_TOKEN`) | Internal control-plane UI |
| `POST /v1/chat/completions` | Team API key | OpenAI-compatible completion |
| `GET /v1/prompts`, `POST /v1/prompts` | Team API key | List/create prompts |
| `GET /v1/prompts/{name}` | Team API key | Read prompt and active version |
| `GET/POST /v1/prompts/{name}/versions` | Team API key | List/create immutable versions |
| `POST /v1/prompts/{name}/activate/{version}` | Team API key | Activate a version |
| `GET/POST /v1/eval-datasets` | Team API key | List/create datasets |
| `GET /v1/eval-datasets/{name}` | Team API key | Read a dataset and cases |
| `POST /v1/evals/run` | Team API key | Run a bounded version/model comparison |
| `GET /v1/evals/{run_id}` | Team API key | Read a team's evaluation result |
| `GET /v1/admin/observability/summary` | `X-Tomato-Admin-Token` | Read latency and spend summaries |

### AI usage log

OpenCode with GPT-6 Luna assisted with implementation, test authoring, code
organization, and documentation. The test suite was run locally; provider
behavior is mocked in automated tests. No live model call was made as part of
the final test run. AI assistance did not replace review of deployment-specific
provider configuration, pricing, or the pending live load test.

Before production rollout:

1. Configure provider URLs/secrets, exact INR prices for every eligible
   provider/model route, team budgets, and rate limits.
2. Apply migrations with `python -m alembic upgrade head`; verify with
   `python -m alembic current` and `python -m alembic check`.
3. Store `TOMATO_ADMIN_TOKEN` and provider credentials in a secret manager.
   Keep chaos mode disabled outside controlled tests.
4. Start the gateway and, where Kafka tracing is enabled, run the trace
   consumer and verify trace rows are arriving.
5. Verify `/health`, `/docs`, authenticated completion behavior, safety
   controls, and the admin summary endpoint.
6. Run the finite load probe only against a local/staging gateway with an
   explicitly budgeted test team; inspect usage and dashboard results afterward.
