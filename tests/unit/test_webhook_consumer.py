import pytest

from events import consumers
from execution.workflows import replay_queue


class FakeRedis:
    def __init__(self):
        self.pending = []
        self.new_entries = []
        self.attempts = {}
        self.acked = []
        self.dead_letters = []

    async def xautoclaim(self, *args, **kwargs):
        entries, self.pending = self.pending, []
        return "0-0", entries, []

    async def xreadgroup(self, *args, **kwargs):
        entries, self.new_entries = self.new_entries, []
        self.pending.extend(entries)
        return [(consumers.WEBHOOK_STREAM_KEY, entries)]

    async def incr(self, key):
        self.attempts[key] = self.attempts.get(key, 0) + 1
        return self.attempts[key]

    async def expire(self, key, ttl):
        return True

    async def xack(self, stream, group, stream_id):
        self.acked.append(stream_id)
        return 1

    async def delete(self, key):
        self.attempts.pop(key, None)

    async def hset(self, redis_key, *, key, value):
        self.dead_letters.append((key, value))


@pytest.mark.asyncio
async def test_consumer_acknowledges_only_after_success(monkeypatch):
    redis = FakeRedis()
    stream_id = "1-0"
    fields = {
        "event_id": "event-1",
        "source": "shop",
        "event_type": "order.updated",
        "payload": '{"event_id":"event-1","data":{}}',
    }
    redis.new_entries = [(stream_id, fields)]
    received = []

    async def handler(event):
        received.append(event)

    async def get_client():
        return redis

    monkeypatch.setattr(consumers, "get_redis_client", get_client)
    worker = consumers.WebhookStreamConsumer(handler)

    assert await worker.run_once() == 1
    assert received[0]["event_id"] == "event-1"
    assert redis.acked == [stream_id]


@pytest.mark.asyncio
async def test_consumer_dead_letters_after_max_attempts(monkeypatch):
    redis = FakeRedis()
    stream_id = "2-0"
    fields = {
        "event_id": "event-2",
        "source": "shop",
        "event_type": "order.updated",
        "payload": '{"event_id":"event-2","data":{}}',
    }
    redis.new_entries = [(stream_id, fields)]

    async def handler(event):
        raise RuntimeError("downstream unavailable")

    async def get_client():
        return redis

    monkeypatch.setattr(consumers, "get_redis_client", get_client)
    monkeypatch.setattr(replay_queue, "get_redis_client", get_client)
    worker = consumers.WebhookStreamConsumer(handler, max_attempts=2)

    await worker.run_once()
    await worker.run_once()

    assert redis.acked == [stream_id]
    assert len(redis.dead_letters) == 1
