import asyncio
import json
from datetime import datetime

import pytest

from memory.manager import MemoryManager
from memory.store import ConversationSession, RedisStore


class FakeLock:
    def __init__(self, lock):
        self.lock = lock

    async def acquire(self):
        await self.lock.acquire()
        return True

    async def release(self):
        self.lock.release()


class FakeRedis:
    def __init__(self):
        self.values = {}
        self.locks = {}
        self.sets = {}

    def lock(self, name, **kwargs):
        return FakeLock(self.locks.setdefault(name, asyncio.Lock()))

    async def get(self, key):
        await asyncio.sleep(0)
        return self.values.get(key)

    async def setex(self, key, ttl, value):
        await asyncio.sleep(0)
        self.values[key] = value
        return True

    async def sadd(self, key, member):
        self.sets.setdefault(key, set()).add(member)

    async def expire(self, key, ttl):
        return True


@pytest.mark.asyncio
async def test_concurrent_session_messages_are_not_lost():
    store = RedisStore("redis://unused")
    client = FakeRedis()
    store._client = client
    session = ConversationSession(
        session_id="shared-session",
        user_id="user",
        tenant_id="tenant-a",
        messages=[],
        created_at=datetime.now(),
        updated_at=datetime.now(),
    )
    await store.save_session(session)
    manager = MemoryManager(store=store, llm_router=None, enable_summarization=False)

    await asyncio.gather(
        manager.add_message(session.session_id, "user", "first", tenant_id="tenant-a"),
        manager.add_message(session.session_id, "user", "second", tenant_id="tenant-a"),
    )

    saved = json.loads(client.values["tenant:tenant-a:session:shared-session"])
    assert {message["content"] for message in saved["messages"]} == {
        "first",
        "second",
    }
