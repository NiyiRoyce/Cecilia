import pytest

from execution.workflows import replay_queue


class FakeRedis:
    def __init__(self):
        self.zadd_calls = []
        self.hset_calls = []

    async def zadd(self, key, mapping):
        self.zadd_calls.append((key, mapping))

    async def hset(self, redis_key, *, key=None, value=None):
        self.hset_calls.append((redis_key, value))


@pytest.mark.asyncio
async def test_retry_is_scheduled(monkeypatch):
    redis = FakeRedis()

    async def get_client():
        return redis

    monkeypatch.setattr(replay_queue, "get_redis_client", get_client)

    await replay_queue.enqueue_retry(
        "1710000000000-0",
        {"event_id": "evt-1"},
        1710000060,
    )

    assert redis.zadd_calls[0][0] == replay_queue.WEBHOOK_RETRY_QUEUE_KEY
    assert list(redis.zadd_calls[0][1].values()) == [1710000060]


@pytest.mark.asyncio
async def test_failed_event_is_written_to_dead_letter(monkeypatch):
    redis = FakeRedis()

    async def get_client():
        return redis

    monkeypatch.setattr(replay_queue, "get_redis_client", get_client)

    await replay_queue.move_to_dead_letter(
        "1710000000000-0",
        {"event_id": "evt-1"},
        "processing failed",
    )

    assert redis.hset_calls[0][0] == replay_queue.WEBHOOK_DEAD_LETTER_QUEUE_KEY
    assert "processing failed" in redis.hset_calls[0][1]
