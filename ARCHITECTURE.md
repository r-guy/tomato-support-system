# Repository layout

```text
tomato-support-system/
├── main.py                         # ASGI entry point (uvicorn / Vercel)
├── tomato_gateway/
│   ├── api/                        # FastAPI routes and HTTP orchestration
│   ├── billing/                    # Budget reservations and usage accounting
│   ├── core/                       # Configuration, database, and data models
│   ├── providers/                  # Upstream clients and circuit breakers
│   ├── security/                   # API-key auth, PII and safety guardrails
│   ├── storage/                    # SQL repositories and semantic cache
│   ├── telemetry/                  # Trace schema, middleware, Kafka, persistence
│   ├── workers/                    # Shadow traffic work
│   ├── admin.py                    # Control-plane CLI
│   └── main.py                     # Application factory/lifespan
├── migrations/                     # Alembic environment and version history
├── examples/                       # Runnable reference agent
├── scripts/                        # Bounded operational tools
├── tests/                          # Unit and integration tests
└── docs/                           # Architecture and implementation notes
```

`main.py` remains at the repository root so ASGI hosts can resolve `main:app`.
The Python package is divided by responsibility while retaining one
`tomato_gateway` import namespace.

## Runtime flow

```mermaid
flowchart LR
    C[OpenAI-compatible client] --> APP[main:app / FastAPI]
    APP --> AUTH[Team key auth and rate limit]
    AUTH --> SAFE[Input PII redaction and blocked-topic checks]
    SAFE --> CACHE{Eligible cache lookup}
    CACHE -->|hit| RESP[Redact and return response]
    CACHE -->|miss| BUDGET[Reserve team budget]
    BUDGET --> ROUTE[Provider routing, retries, circuit breakers]
    ROUTE --> A[Provider A]
    ROUTE --> B[Provider B]
    A --> OUT[Validate, redact, account usage]
    B --> OUT
    OUT --> RESP
    OUT -. opt-in, best-effort .-> SHADOW[Shadow candidate call]
    SHADOW --> DB[(Postgres)]
    APP --> PROMPTS[Prompt registry and evaluations]
    PROMPTS --> DB
    APP -. request trace .-> TQ[Bounded Kafka publisher queue]
    TQ -. when Kafka is configured .-> K[Kafka]
    K --> CONSUMER[Trace consumer]
    CONSUMER --> DB
    CACHE <--> DB
```

The semantic cache is opt-in. The API key and admin UI are separate trust
boundaries; team callers use bearer keys, while `/admin` uses HTTP Basic with
`TOMATO_ADMIN_TOKEN`.

## Data model

```mermaid
erDiagram
    TEAMS ||--o{ API_KEYS : owns
    TEAMS ||--o{ POLICIES : configures
    TEAMS ||--o| TEAM_GUARDRAIL_SETTINGS : configures
    TEAMS ||--o| TEAM_ROUTING_POLICIES : configures
    TEAMS ||--o| TEAM_SHADOW_POLICIES : configures
    TEAMS ||--o{ BUDGET_RESERVATIONS : reserves
    API_KEYS ||--o{ BUDGET_RESERVATIONS : requests
    BUDGET_RESERVATIONS ||--o| USAGE_RECORDS : settles_to
    TEAMS ||--o{ SEMANTIC_CACHE_ENTRIES : scopes
    TEAMS ||--o{ SHADOW_RESULTS : owns
    TEAMS ||--o{ REGISTERED_PROMPTS : owns
    REGISTERED_PROMPTS ||--o{ PROMPT_VERSIONS : versions
    TEAMS ||--o{ EVALUATION_DATASETS : owns
    EVALUATION_DATASETS ||--o{ EVALUATION_CASES : contains
    TEAMS ||--o{ EVALUATION_RUNS : owns
    EVALUATION_DATASETS ||--o{ EVALUATION_RUNS : evaluates
    EVALUATION_RUNS ||--o{ EVALUATION_RESULTS : records
    EVALUATION_CASES ||--o{ EVALUATION_RESULTS : case
    PROMPT_VERSIONS ||--o{ EVALUATION_RESULTS : version
```

`MODEL_PRICING` is keyed by provider/model and is used during reservation and
settlement. `TRACE_RECORDS` stores privacy-minimized request events; its
`team_id` and `api_key_id` are identifiers rather than enforced foreign keys.
`BUDGET_RESERVATIONS` is the accounting source for a request, and each
`USAGE_RECORDS` row settles one reservation.

## Trade-offs

- Provider round-robin position and circuit-breaker state are process-local;
  concurrent serverless instances do not share that state.
- Kafka publishing uses a bounded in-process queue, so events can be dropped on
  queue overflow or serverless shutdown. Do not treat it as a durable queue.
- Evaluation and shadow work use in-process background tasks. The database
  persists results, but queued work is not guaranteed to survive a process
  interruption.
- Budget enforcement fails closed when pricing is missing. Development can
  explicitly use `USE_BUDGET=false`; production should enable budget checks.
- Semantic caching is disabled by default because it persists redacted prompt
  and response content; teams must opt in according to their retention policy.
- The reference refund tool only reads the sample order facts. It deliberately
  has no refund-submission side effect.
