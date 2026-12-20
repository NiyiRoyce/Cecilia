# AI Support Agent

A Python/FastAPI service for tenant-aware AI support conversations. The
application combines an LLM-backed orchestration flow, conversation memory,
tenant-scoped knowledge retrieval, and a separately available tool-execution
framework. It also accepts signed webhooks and durably places them on a Redis
Stream for downstream consumers.

## Architecture

```mermaid
flowchart TD
    Client[Client system] --> API[FastAPI API]
    API --> Auth[API key and tenant resolution]
    Auth --> Chat[Chat and session routes]
    Chat --> Memory[Memory manager]
    Chat --> Router[Orchestration router]
    Router --> Agents[Intent, knowledge, orders, tickets, escalation agents]
    Router --> Retriever[Knowledge retriever]
    Retriever --> Embedder[OpenAI embeddings]
    Retriever --> Chroma[(Chroma vector store<br/>tenant filtered)]
    Agents --> LLM[LLM router]
    LLM --> Providers[OpenAI and/or Anthropic providers]

    ToolAPI[Tool execution framework] --> Dispatcher[Execution dispatcher]
    Dispatcher --> Executor[Tool executor and safety checks]
    Executor --> Integrations[Registered integration tools]

    Webhook[Signed webhook request] --> WebhookAPI[Webhook ingress]
    WebhookAPI --> Stream[(Redis Stream<br/>support:webhooks)]
    Stream --> Consumer[External downstream consumer]
```

### Request and chat flow

1. FastAPI exposes health checks and `/api/v1` chat, session, and webhook
   routes. Request, tenant, logging, and optional rate-limit middleware are
   configured in `app/main.py`.
2. Protected routes resolve the API key to a tenant. The chat route passes that
   tenant ID to session reads and writes and into orchestration.
3. `OrchestrationRouter` builds request context, classifies intent, checks for
   ambiguity, builds an execution plan, runs the configured agent/data-fetch
   actions, and applies escalation and fallback policies.
4. Agents call the `LLMRouter`, which selects configured OpenAI/Anthropic
   providers and can fall back to another configured provider.
5. Knowledge lookups require the request tenant. Retrieval filters vector
   searches by tenant and does not fall back to unfiltered documents.
6. Conversation history is managed through `MemoryManager`. The application
   uses in-memory storage by default and Redis storage in production when
   `REDIS_URL` is configured.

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
event is persisted. This service is an ingress bridge: a downstream consumer
is responsible for processing, retries, recovery, and dead-letter handling.

## Repository layout

| Path | Responsibility |
| --- | --- |
| `app/` | FastAPI app factory, routes, middleware, authentication dependencies, and schemas |
| `agents/` | Intent, knowledge, order, ticket, and escalation agents and prompts |
| `orchestration/` | Request context, intent-driven planning, ambiguity handling, and policies |
| `execution/` | Tool registry, dispatcher, executor, safety controls, integrations, and workflow helpers |
| `knowledge/` | Tenant-tagged document ingestion, chunking, embeddings, retrieval, and Chroma vector store |
| `memory/` | Conversation sessions, tenant ownership checks, validation, and summarization |
| `llm/` | Provider adapters, model routing, fallback, prompts, and guardrails |
| `events/` | Event schemas, Redis Stream webhook persistence, and consumer helpers |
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
   `WEBHOOK_SHARED_SECRET` and a Redis connection. See [Deployment](docs/deployment.md)
   for production requirements and integration details.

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
