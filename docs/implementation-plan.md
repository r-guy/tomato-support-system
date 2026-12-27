# Tomato AI Platform: Implementation Plan

## 1. Your Problem Statement

**The Challenge:** Tomato currently faces unpredictable costs and service instability due to direct calls to 5 different LLM providers. This leads to poor customer support experiences during outages, lack of visibility into prompt versions, and potential data leakage via logs.

**The Goal:** Build an internal, robust, OpenAI-compatible AI gateway to centralize LLM access, control costs, ensure reliability, and provide governance for all 40 product teams.

**Key Outcomes:**
*   **Reliability:** Implement automatic fallback, circuit breakers, and chaos testing resilience.
*   **Cost Control:** Enforce per-team budgets and rate limits.
*   **Governance:** Centralize prompt management, versioning, and evaluation.
*   **Security/Compliance:** Implement PII redaction and content guardrails.
*   **Observability:** Provide end-to-end tracing for every request.
*   **Proof of Concept:** Deploy and run a real end-to-end agent (e.g., a refund-resolution agent) through the new platform.

## 2. Implementation Roadmap (10 Stages)

This roadmap breaks the project into sequential, deliverable stages, building capabilities piece by piece.

### Stage 1: Foundation & Basic Gateway (M1 Initial)
*   **Goal:** Establish the basic service contract and connectivity.
*   **Pieces:**
    *   Set up the Python Gateway structure and basic request handling.
    *   Implement the core `POST /v1/chat/completions` endpoint connecting to **Provider A**.
    *   Implement basic streaming (SSE) functionality.

### Stage 2: Dual Provider Integration & Routing (M1 Completion)
*   **Goal:** Enable multi-provider support and initial routing logic.
*   **Pieces:**
    *   Integrate **Provider B** into the Gateway.
    *   Implement basic routing logic (e.g., round-robin or simple policy).
    *   Implement the Chaos Hook mechanism (`X-Tomato-Chaos`) to test provider failure.

### Stage 3: Core Resilience & Fallback (M2 Initial)
*   **Goal:** Implement safety mechanisms to handle provider failures.
*   **Pieces:**
    *   Implement circuit breaker pattern for each provider route.
    *   Implement automatic fallback logic on 429, 5xx, and timeouts.
    *   Implement exponential backoff and retry strategies.

### Stage 4: Per-Team Access & Authentication (M3 Initial)
*   **Goal:** Securely isolate API keys and implement initial rate limiting.
*   **Pieces:**
    *   Set up **Postgres** for the Control Plane data model (Teams, API Keys, Policies).
    *   Implement per-team API key validation for the gateway.
    *   Implement per-key rate limiting (per minute).

### Stage 5: Budgeting & Usage Accounting (M3 Completion)
*   **Goal:** Implement financial controls and accurate usage tracking.
*   **Pieces:**
    *   Implement token and currency budget tracking (₹) per team.
    *   Implement usage accounting that matches provider token counts.
    *   Implement explicit 429 responses based on budget/rate limits.

### Stage 6: Observability Infrastructure (M7 Initial)
*   **Goal:** Set up the asynchronous data pipeline for tracing.
*   **Pieces:**
    *   Implement the message producer in the Gateway to send trace events to **Kafka**.
    *   Set up the Kafka consumer/processor to write traces to **Postgres**.
    *   Define the structured trace schema.

### Stage 7: Semantic Caching (M4 Initial)
*   **Goal:** Introduce the first layer of performance optimization.
*   **Pieces:**
    *   Set up **Redis** for fast cache lookups (short-term/token-level cache).
    *   Implement embedding generation for prompt/response content.
    *   Integrate **pgvector** to store embeddings and manage semantic similarity lookups.
    *   Implement the per-team, configurable similarity threshold and TTL.

### Stage 8: Guardrails & Safety (M5 Initial)
*   **Goal:** Add critical safety layers to prevent bad outputs and data leakage.
*   **Pieces:**
    *   Implement PII Redaction logic (phone, email, Aadhaar, PAN) on input/output streams.
    *   Implement the blocked topics policy enforcement.
    *   Implement JSON-schema output validation with an automatic repair retry mechanism.

### Stage 9: Prompt Registry & Evals (M6 Initial)
*   **Goal:** Implement the governance layer for prompt management.
*   **Pieces:**
    *   Set up the Postgres schema for versioned prompts and evaluation datasets.
    *   Implement the Prompt Registry API endpoint.
    *   Implement the framework for running comparative evaluations (v1 vs v2 across models).

### Stage 10: Finalization, Agent, & Documentation (M8 & G1/G2)
*   **Goal:** Final integration, end-to-end testing, and operational readiness.
*   **Pieces:**
    *   Build the **Reference Agent** (e.g., refund-resolution agent) to run end-to-end through the gateway.
    *   Finalize the Observability Dashboard data retrieval (p50/p95 latency, spend by team).
    *   Implement load testing setup (G2) and finalize all API documentation (G1).