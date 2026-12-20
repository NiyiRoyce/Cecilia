import pytest
import time
import hmac
import hashlib
from fastapi.testclient import TestClient

from app.main import app
from config.settings import settings


@pytest.fixture(autouse=True)
def set_secret(monkeypatch):
    monkeypatch.setattr(settings, "webhook_shared_secret", "shh-secret")


@pytest.fixture(autouse=True)
def fake_webhook_queue(monkeypatch):
    async def enqueue(**kwargs):
        return True, "1710000000000-0"

    monkeypatch.setattr("app.api.webhooks.enqueue_webhook", enqueue)


def sign(payload: bytes, secret: str) -> str:
    return hmac.new(secret.encode(), payload, hashlib.sha256).hexdigest()


def webhook_body(event_id="evt-1"):
    return (
        '{"event_id":"' + event_id + '","event_type":"order.created","source":"shop",'
        '"data":{"order_id":"1"}}'
    ).encode()


def test_valid_signature_accepted():
    client = TestClient(app)
    body = webhook_body()
    ts = str(int(time.time()))
    sig = sign(body, settings.webhook_shared_secret)

    resp = client.post(
        "/api/v1/webhooks",
        content=body,
        headers={
            "X-Webhook-Signature": sig,
            "X-Webhook-Timestamp": ts,
        },
    )

    assert resp.status_code == 202
    assert resp.json()["event_id"] == "evt-1"
    assert resp.json()["duplicate"] is False
    assert resp.json()["message"] == "Webhook accepted for downstream processing"


def test_duplicate_event_is_reported_as_already_accepted(monkeypatch):
    async def enqueue(**kwargs):
        return False, "1710000000000-0"

    monkeypatch.setattr("app.api.webhooks.enqueue_webhook", enqueue)
    client = TestClient(app)
    body = webhook_body()
    ts = str(int(time.time()))

    response = client.post(
        "/api/v1/webhooks",
        content=body,
        headers={
            "X-Webhook-Signature": sign(body, settings.webhook_shared_secret),
            "X-Webhook-Timestamp": ts,
        },
    )

    assert response.status_code == 202
    assert response.json()["duplicate"] is True
    assert response.json()["stream_id"] == "1710000000000-0"


def test_invalid_signature_rejected():
    client = TestClient(app)
    body = webhook_body()
    ts = str(int(time.time()))
    resp = client.post(
        "/api/v1/webhooks",
        content=body,
        headers={
            "X-Webhook-Signature": "bad",
            "X-Webhook-Timestamp": ts,
        },
    )
    assert resp.status_code == 401


def test_timestamp_bound_signature_is_accepted():
    client = TestClient(app)
    body = webhook_body()
    ts = str(int(time.time()))
    signed = ts.encode() + b"." + body
    sig = hmac.new(
        settings.webhook_shared_secret.encode(),
        signed,
        hashlib.sha256,
    ).hexdigest()

    response = client.post(
        "/api/v1/webhooks",
        content=body,
        headers={
            "X-Webhook-Signature": sig,
            "X-Webhook-Timestamp": ts,
        },
    )

    assert response.status_code == 202


def test_previous_secret_is_accepted_during_rotation(monkeypatch):
    monkeypatch.setattr(settings, "webhook_shared_secret_previous", "previous-secret")
    client = TestClient(app)
    body = webhook_body()
    ts = str(int(time.time()))

    response = client.post(
        "/api/v1/webhooks",
        content=body,
        headers={
            "X-Webhook-Signature": sign(body, "previous-secret"),
            "X-Webhook-Timestamp": ts,
        },
    )

    assert response.status_code == 202


def test_stale_timestamp_rejected():
    client = TestClient(app)
    body = webhook_body()
    ts = str(int(time.time()) - 10000)
    sig = sign(body, settings.webhook_shared_secret)

    resp = client.post(
        "/api/v1/webhooks",
        content=body,
        headers={
            "X-Webhook-Signature": sig,
            "X-Webhook-Timestamp": ts,
        },
    )
    assert resp.status_code == 400


def test_missing_event_id_is_rejected():
    client = TestClient(app)
    body = b'{"event_type":"order.created","source":"shop","data":{"order_id":"1"}}'
    ts = str(int(time.time()))

    response = client.post(
        "/api/v1/webhooks",
        content=body,
        headers={
            "X-Webhook-Signature": sign(body, settings.webhook_shared_secret),
            "X-Webhook-Timestamp": ts,
        },
    )

    assert response.status_code == 400


def test_queue_failure_is_not_reported_as_accepted(monkeypatch):
    from events.redis_streams import WebhookQueueError

    async def unavailable(**kwargs):
        raise WebhookQueueError("Redis unavailable")

    monkeypatch.setattr("app.api.webhooks.enqueue_webhook", unavailable)
    client = TestClient(app)
    body = webhook_body()

    response = client.post(
        "/api/v1/webhooks",
        content=body,
        headers={
            "X-Webhook-Signature": sign(body, settings.webhook_shared_secret),
            "X-Webhook-Timestamp": str(int(time.time())),
        },
    )

    assert response.status_code == 503


@pytest.mark.asyncio
async def test_redis_stream_enqueue_deduplicates_atomically(monkeypatch):
    from app.schemas.request import WebhookRequest
    from events import redis_streams

    class FakeRedis:
        def __init__(self):
            self.idempotency = {}
            self.entries = []

        async def eval(self, script, key_count, dedupe_key, stream_key, *args):
            if dedupe_key in self.idempotency:
                return [0, self.idempotency[dedupe_key]]
            stream_id = f"1-{len(self.entries)}"
            self.idempotency[dedupe_key] = stream_id
            self.entries.append((stream_key, args))
            return [1, stream_id]

    redis = FakeRedis()

    async def get_client():
        return redis

    monkeypatch.setattr(redis_streams, "_get_redis_client", get_client)
    event = WebhookRequest(
        event_id="evt-1",
        event_type="order.created",
        source="shop",
        data={"order_id": "1"},
    )

    event_data = event.model_dump(mode="json")
    first = await redis_streams.enqueue_webhook(
        event.event_id, event.source, event.event_type, event_data
    )
    duplicate = await redis_streams.enqueue_webhook(
        event.event_id, event.source, event.event_type, event_data
    )

    assert first == (True, "1-0")
    assert duplicate == (False, "1-0")
    assert len(redis.entries) == 1
