# Cecilia

Cecilia is a Python/FastAPI service for tenant-aware AI support conversations. The
application combines an LLM-backed orchestration flow, conversation memory,
tenant-scoped knowledge retrieval, and a separately available tool-execution
framework. It also accepts signed webhooks and durably places them on a Redis
Stream for a separately run, at-least-once consumer worker.

## Architecture

```mermaid
flowchart TD
    Client[Client system] --> API[FastAPI API]
    API --> Auth[API key and tenant resolution]
    Auth --> Limits[Shared request and plan limits]
    Limits --> Chat[Chat, session and usage routes]
    Chat --> Memory[Memory manager]
    Memory --> Redis[(Redis<br/>sessions, locks, quotas, idempotency)]
    Chat --> Router[Orchestration router]
    Router --> Agents[Intent, knowledge, orders, tickets, escalation agents]
    Router --> Retriever[Knowledge retriever]
    Retriever --> Embedder[OpenAI embeddings]
    Retriever --> Chroma[(Chroma<br/>tenant filtered, local or HTTP)]
    Agents --> LLM[LLM router]
    LLM --> Providers[OpenAI and/or Anthropic providers]

    ToolAPI[Tool execution framework] --> Dispatcher[Execution dispatcher]
    Dispatcher --> Executor[Tool executor and safety checks]
    Executor --> Integrations[Registered integration tools]

    Webhook[Signed webhook request] --> WebhookAPI[Webhook ingress]
    WebhookAPI --> Stream[(Redis Stream<br/>support:webhooks)]
    Stream --> Consumer[Webhook worker<br/>consumer group, retries, DLQ]
```

### Request and chat flow

1. FastAPI exposes health checks and `/api/v1` chat, session, usage, and
   webhook routes. Authenticated requests resolve to a tenant before shared
   Redis-backed rate limiting is applied.
2. The chat route enforces plan request quotas and bounded global/per-tenant
   concurrency. With Redis configured, both controls are shared across API
   replicas. Without Redis, development uses process-local rate and concurrency
   limits; it does not provide production-grade shared quotas.
3. `OrchestrationRouter` builds request context, classifies intent, checks for
   ambiguity, builds an execution plan, runs the configured agent/data-fetch
   actions, and applies escalation and fallback policies.
4. Agents call the `LLMRouter`, which selects configured OpenAI/Anthropic
   providers and can fall back to another configured provider.
5. Knowledge lookups require the request tenant. Retrieval filters vector
   searches by tenant and does not fall back to unfiltered documents.
6. Conversation history is managed through `MemoryManager`. Redis-backed
   mutations acquire a tenant-scoped session lock so concurrent requests do not
   overwrite one another. Chat requests with an `Idempotency-Key` replay a
   completed response instead of processing the same request again.
7. Tenant records and API-key mappings are persistent Redis keys. Existing
   expiring mappings are made persistent when successfully resolved. This
   requires Redis persistence and a non-evicting production configuration;
   Redis is not a substitute for a separately backed-up tenant database.

### Tool execution boundary

`execution/core/dispatcher.py` and `execution/core/executor.py` provide a
registry-based framework for validating, limiting, retrying, timing, and
executing registered tools. Chat tool actions are dispatched through this
boundary; agents may propose or classify work but do not execute external
side effects directly. The dispatcher requires tenant context and a configured
authorization policy for tools marked `requires_auth`. `read_only` is not an
authorization decision.

Write-capable actions additionally require a verified `ApprovalDecision`, a
client-supplied `Idempotency-Key`, and Redis-backed idempotency storage.
The application does not currently configure authorization or human-approval
providers, so external integrations fail closed until those providers are
implemented and injected. The chat endpoint scopes the idempotency key to each
planned action; Redis records results for
`EXECUTION_IDEMPOTENCY_TTL_SECONDS` (default: 24 hours).

### Webhook boundary

`POST /api/v1/webhooks` verifies an HMAC-SHA256 signature and timestamp,
validates a stable event ID, then atomically deduplicates and writes the event
to the `support:webhooks` Redis Stream. It returns `202 Accepted` after the
event is persisted. Run `python -m events.consumers` as a separate worker and
configure `WEBHOOK_HANDLER=package.module:async_handler`. The worker recovers
stale pending entries, retries failures up to five deliveries, and writes
exhausted events to a dead-letter hash. Processing is at-least-once: handlers
must make business side effects idempotent. Webhook signature configuration is
currently shared at the service level, not provisioned independently per tenant.

### Plans, usage and scaling limits

Tenant plans are `free`, `paid`, and `enterprise`; provisioning helpers accept a
plan, and `update_tenant_plan` changes it. Defaults are 100, 1,000, and
unlimited requests per day, with 2, 10, and unlimited concurrent chat requests.
`LLM_MAX_CONCURRENT_REQUESTS` is a shared global cap (default 100). The
`/api/v1/usage` endpoint reports the authenticated tenant's current plan,
limits, daily requests, monthly tokens, and monthly estimated cost.

Monthly token and cost quotas are configurable per plan. A value of `0` means
that dimension is unlimited. Usage is recorded after orchestration; when a
monthly limit is reached, new requests are rejected, but already in-flight
requests can take usage over the limit. Set explicit limits for a production
plan and account for this concurrency overshoot.

The Redis concurrency reservation expires after
`LLM_CONCURRENCY_LEASE_SECONDS` (default 600 seconds) if a worker crashes; set
it longer than the longest expected orchestration. Chat idempotency is
fail-closed: if a process crashes after reserving a key but before saving a
completed response, the key remains `processing` until its TTL expires. Reconcile
any uncertain external action before retrying it with a new key.

For multiple API replicas, configure a managed/shared Redis deployment and set
`RAG_VECTOR_STORE_HOST` to a shared Chroma HTTP service. Leaving that value
unset uses local persistent Chroma, which is suitable for development or a
single instance, not a horizontally scaled deployment. This repository does
not include a load test proving a particular tenant, conversation, or request
throughput target.

## Repository layout

| Path | Responsibility |
| --- | --- |
| `app/` | FastAPI app factory, routes, shared tenant limits/usage, middleware, authentication dependencies, and schemas |
| `agents/` | Intent, knowledge, order, ticket, and escalation agents and prompts |
| `orchestration/` | Request context, intent-driven planning, ambiguity handling, and policies |
| `execution/` | Tool registry, dispatcher, executor, safety controls, integrations, and workflow helpers |
| `knowledge/` | Tenant-tagged document ingestion, chunking, embeddings, retrieval, and Chroma vector store |
| `memory/` | Conversation sessions, tenant ownership checks, validation, and summarization |
| `llm/` | Provider adapters, model routing, fallback, prompts, and guardrails |
| `events/` | Redis Stream webhook persistence and at-least-once consumer worker |
| `domain/` | Tenant and support-domain models and policies |
| `config/` | Environment-backed settings and YAML configuration |
| `observability/` | Logging, tracing, metrics, cost tracking, and alert helpers |
| `scripts/` | Tenant-aware knowledge ingestion, index rebuild, embedding backfill, and chaos utilities |
| `tests/` | API, security, integration, and unit tests |
| `docs/` | Deployment, monitoring, incident response, and design documentation |

## Run locally

Requirements: Python 3.11+ and, for local Redis-backed webhook testing, Docker
Compose. The Docker image runs the API on port 80; the Compose service maps it
to port 8000.

1. Create a virtual environment and install dependencies:

   ```bash
   python -m venv .venv
   source .venv/bin/activate
   python -m pip install -r requirements.txt
   ```

2. Configure environment variables:

   ```bash
   cp .env.example .env
   ```

   Set at least one supported LLM provider key. For webhook ingestion, configure
   `WEBHOOK_SHARED_SECRET` and a Redis connection. To process events, set
   `WEBHOOK_HANDLER` to an async handler import path and run the worker
   separately. See [Deployment](docs/deployment.md) for production requirements.

3. Start the API:

   ```bash
   uvicorn app.main:app --reload --port 8000
   ```

   Health endpoints are available at `/health` and `/health/ready`. API
   documentation is exposed at `/docs` when debug mode is enabled.

To run the local Redis service and API with Compose:

```bash
docker compose up --build
```

Run a configured webhook worker separately:

```bash
WEBHOOK_HANDLER=your_package.webhooks:handle_event python -m events.consumers
```

## Tenant knowledge operations

Knowledge documents must be ingested with their owning tenant ID. Untagged
legacy documents are excluded from tenant-scoped retrieval; migrate or
re-ingest them before relying on them:

```bash
python scripts/ingest_docs.py ./tenant-docs --tenant-id YOUR_TENANT_ID
python scripts/rebuild_index.py --tenant-id YOUR_TENANT_ID
python scripts/backfill_embeddings.py --tenant-id YOUR_TENANT_ID
```

Index clearing is limited to the specified tenant. Read [Deployment](docs/deployment.md)
for further operational guidance.

## Tenant plans and chat idempotency

Provisioning code can assign a plan with
`add_tenant_api_key_mapping(..., plan="paid")`; update existing plans with
`update_tenant_plan(tenant_id, "enterprise")`. Configure per-plan limits using
the `FREE_PLAN_*`, `PAID_PLAN_*`, and `ENTERPRISE_PLAN_*` variables documented
in [.env.example](.env.example). Zero monthly token/cost limits mean unlimited.

Clients should send an `Idempotency-Key` with chat requests when retrying after
network failures. Replays return the original completed response; a request
still processing returns `409`. Redis-backed request idempotency requires
`REDIS_URL`. Do not reuse a key for a different payload.

## Tests and checks

```bash
python -m pytest tests/
ruff check .
ruff format --check .
mypy app/ agents/ llm/ orchestration/ memory/ knowledge/ --ignore-missing-imports
```

The CI workflow runs tests, Ruff lint and formatting checks, and the listed
MyPy target. It does not currently build or push a Docker image.

## Documentation

- [Deployment and integration](docs/deployment.md)
- [Technical design](docs/technical_design.md)
- [Monitoring](docs/monitoring.md)
- [Incident response](docs/incident_response.md)
- [Failure scenarios](docs/failure_scenarios.md)
- [Cost management](docs/cost_management.md)
- [Security policy](SECURITY.md)
