# Deployment Guide

## Prerequisites

- Python 3.12+
- Docker & Docker Compose
- A persistent, highly available Redis deployment for production
- OpenAI API key (or Anthropic)
- A Chroma vector store; use the HTTP service configuration for multiple API
  replicas

## Environment Setup

Set `APP_NAME=Cecilia` to use the product name in API metadata and logs. Existing
deployment resource names do not change automatically when the display name is
updated; migrate Kubernetes and systemd resources deliberately and update
monitoring, alerting, and rollback references together.

1. Clone the repository:
```bash
git clone <repository-url>
cd Turbham
```

2. Create virtual environment:
```bash
python -m venv venv
source venv/bin/activate  # On Windows: venv\Scripts\activate
```

3. Install dependencies:
```bash
pip install -r requirements.txt
```

4. Set environment variables:
```bash
cp .env.example .env
# Edit .env with your API keys and settings
```

Required environment variables:
- `OPENAI_API_KEY` or `ANTHROPIC_API_KEY`
- `REDIS_URL` (for production memory)
- `WEBHOOK_SHARED_SECRET` (for signed webhook ingress)
- `APP_ENV=production`
- `LOG_LEVEL=INFO`
- `OTLP_ENDPOINT` (optional, for tracing)
- `RAG_VECTOR_STORE_HOST` (required operationally when running multiple API
  replicas)

Set `WEBHOOK_HANDLER=package.module:async_handler` in the worker environment to
enable webhook processing. The API process does not start a worker.

## Webhook event integration

`POST /api/v1/webhooks` verifies the raw request body with HMAC-SHA256 and the
configured `WEBHOOK_SHARED_SECRET`. Send the signature as a hex digest in
`X-Webhook-Signature` (optionally prefixed with `sha256=`) and a Unix timestamp
in `X-Webhook-Timestamp`. Signed JSON bodies must include a stable `event_id`,
`event_type`, and `data`; `source` is optional.

For replay-resistant signatures, sign the exact bytes using
`<timestamp>.<raw-request-body>`. The server also accepts raw-body signatures
for development compatibility. The timestamp is accepted only within five
minutes of server time.

For secret rotation, set `WEBHOOK_SHARED_SECRET_PREVIOUS` during the transition.
It is accepted for validation until the previous key is removed.

The endpoint returns `202 Accepted` only after Redis Streams has durably
accepted the event. Events are written to `support:webhooks`; repeated
`source`/`event_id` pairs return the existing stream ID rather than adding a
second entry. Deduplication records expire after
`WEBHOOK_IDEMPOTENCY_TTL_SECONDS` (30 days by default).

Run the included consumer in a separate process:

```bash
WEBHOOK_HANDLER=your_package.webhooks:handle_event python -m events.consumers
```

The worker creates a consumer group from the beginning of the stream, recovers
stale pending entries after 30 seconds, and dead-letters an event after five
failed deliveries. It acknowledges successful processing only after the
handler returns. Delivery is at-least-once: a process can crash after a
downstream side effect and before `XACK`, so the handler must be idempotent.
Inspect and resolve dead-letter entries operationally; no admin replay endpoint
is provided.

Webhook signatures currently use a service-wide secret, not per-tenant
integration credentials. Do not use this as a tenant-specific integration
boundary. Keep write-capable integrations disabled until tenant authorization,
credential storage, and approval providers are configured.

Redis stores tenant records, sessions, distributed locks, request and usage
limits, idempotency records, and webhook streams. Use a persistent monitored
Redis primary with backups, authentication, TLS where available, and a
non-evicting memory policy. The Redis scripts currently assume a single Redis
primary and are not configured for Redis Cluster cross-slot execution. Do not
trim streams until all consumer groups have processed their entries.

Tenant records and new API-key mappings do not expire. Older records created
with a TTL are made persistent when successfully resolved; re-provision tenants
whose old mapping may already have expired. `revoke_tenant_api_key` removes a
key mapping without deleting the tenant record.

## Tenant knowledge and tool actions

Knowledge documents must be ingested with the owning tenant ID. Retrieval,
backfills, and index clearing are scoped to that tenant; untagged legacy
documents are not returned by tenant queries. Re-ingest or explicitly migrate
existing documents before enabling tenant knowledge retrieval:

```bash
python scripts/ingest_docs.py ./tenant-docs --tenant-id YOUR_TENANT_ID
python scripts/rebuild_index.py --tenant-id YOUR_TENANT_ID
python scripts/backfill_embeddings.py --tenant-id YOUR_TENANT_ID
```

`--clear` on `ingest_docs.py` and the rebuild script clear only the specified
tenant's documents.

Tool execution must pass through `ExecutionDispatcher`, which requires tenant
context and a configured authorization policy for authenticated tools.
`read_only` is not authorization. Write-capable tools additionally require a
verified human-approval decision, an `Idempotency-Key` on the chat request,
and Redis idempotency storage. The application does not configure tenant
authorization or a human-approval workflow by default, so external tool
actions fail closed until those providers are installed. Configure
`EXECUTION_IDEMPOTENCY_TTL_SECONDS` to set the Redis record lifetime (default:
24 hours); keep Redis available and persistent for the configured retention
period.

## Local Development

1. Start dependencies:
```bash
docker-compose up -d redis
```

2. Run the application:
```bash
uvicorn app.main:app --reload
```

3. Access API at http://localhost:8000

## Production Deployment

### Tenant quotas and usage

Plan defaults are 100 requests/day and two concurrent chat requests for `free`,
1,000/day and ten concurrent requests for `paid`, and unlimited plan-level
limits for `enterprise`. A shared global chat concurrency cap defaults to 100.
Configure `FREE_PLAN_*`, `PAID_PLAN_*`, `ENTERPRISE_PLAN_*`,
`LLM_MAX_CONCURRENT_REQUESTS`, and `LLM_CONCURRENCY_LEASE_SECONDS` in the
environment. A zero quota means unlimited.

Monthly token and estimated-cost usage is stored per tenant and exposed at
`GET /api/v1/usage`. Set nonzero monthly limits to reject new requests once
recorded usage reaches the limit. Usage is recorded after orchestration, so
in-flight requests can overshoot a monthly quota. The defaults leave monthly
token and cost limits unlimited.

The shared API rate limiter returns `503` if Redis is configured but unavailable;
it does not silently fall back to per-process limits in production. Chat
idempotency requires an `Idempotency-Key` and Redis. Replays return the original
completed response; a request still marked processing returns `409` rather
than being re-executed. A process crash can leave that reservation processing
until `CHAT_IDEMPOTENCY_TTL_SECONDS` expires (24 hours by default); reconcile
uncertain tool side effects before retrying with a new key.

The distributed LLM concurrency lease expires after
`LLM_CONCURRENCY_LEASE_SECONDS` (600 seconds by default) to recover capacity
after a crashed worker. Configure it above the maximum expected orchestration
duration.

### Docker Deployment

1. Build the image:
```bash
docker build -t cecilia .
```

2. Run with Docker Compose:
```bash
docker-compose -f docker-compose.prod.yml up -d
```

### Manual Deployment

1. Set up persistent Redis and a shared Chroma HTTP service. Configure
   `RAG_VECTOR_STORE_HOST`, `RAG_VECTOR_STORE_PORT`, and
   `RAG_VECTOR_STORE_SSL`; leaving the host unset selects local on-disk Chroma
   and is not suitable for multiple API replicas.

2. Configure reverse proxy (nginx):
```nginx
server {
    listen 80;
    server_name your-domain.com;

    location / {
        proxy_pass http://127.0.0.1:8000;
        proxy_set_header Host $host;
        proxy_set_header X-Real-IP $remote_addr;
    }

    location /metrics {
        proxy_pass http://127.0.0.1:8000/metrics;
        allow 10.0.0.0/8;  # Restrict access to monitoring
        deny all;
    }
}
```

3. Set up systemd service:
```ini
[Unit]
Description=Cecilia customer support API
After=network.target

[Service]
User=ai-support
WorkingDirectory=/path/to/app
ExecStart=/path/to/venv/bin/uvicorn app.main:app --host 0.0.0.0 --port 8000
Restart=always

[Install]
WantedBy=multi-user.target
```

4. Enable and start service:
```bash
sudo systemctl enable cecilia
sudo systemctl start cecilia
```

## Initial Setup

1. Ingest knowledge base:
```bash
python scripts/ingest_docs.py ./docs --tenant-id YOUR_TENANT_ID
```

2. Rebuild vector index (if needed):
```bash
python scripts/rebuild_index.py --tenant-id YOUR_TENANT_ID
```

3. Backfill embeddings (if needed):
```bash
python scripts/backfill_embeddings.py --tenant-id YOUR_TENANT_ID
```

## Scaling Considerations

- Use Redis for memory store in production
- Scale LLM providers based on load
- Monitor memory usage and vector store performance
- Consider load balancer for multiple instances

## Security Checklist

- [ ] API keys stored securely (not in code)
- [ ] HTTPS enabled
- [ ] Rate limiting configured
- [ ] CORS properly restricted
- [ ] Secrets rotated regularly
- [ ] Audit logging enabled
