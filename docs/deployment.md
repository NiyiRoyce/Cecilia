# Deployment Guide

## Prerequisites

- Python 3.12+
- Docker & Docker Compose
- Redis (for production memory store)
- OpenAI API key (or Anthropic)
- ChromaDB (vector store)

## Environment Setup

1. Clone the repository:
```bash
git clone <repository-url>
cd Agentic_Support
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

This service is an ingress bridge, not an internal event processor. A consumer
in the existing system should create its own Redis consumer group, process each
entry, and acknowledge it only after its work succeeds. Consumers own pending
entry recovery, retries, and dead-letter handling. For example:

```text
XGROUP CREATE support:webhooks my-support-system $ MKSTREAM
XREADGROUP GROUP my-support-system worker-1 COUNT 10 BLOCK 5000 STREAMS support:webhooks '>'
XACK support:webhooks my-support-system <stream-entry-id>
```

Use a persistent, monitored Redis deployment and an authenticated Redis
connection in production. Do not trim stream entries until all consumer groups
have processed them.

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

### Docker Deployment

1. Build the image:
```bash
docker build -t ai-support-agent .
```

2. Run with Docker Compose:
```bash
docker-compose -f docker-compose.prod.yml up -d
```

### Manual Deployment

1. Set up Redis and ChromaDB services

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
Description=AI Support Agent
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
sudo systemctl enable ai-support-agent
sudo systemctl start ai-support-agent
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
