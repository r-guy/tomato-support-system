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
