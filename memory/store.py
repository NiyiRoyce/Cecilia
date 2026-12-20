# memory store
"""Memory store implementations for conversation persistence."""

from abc import ABC, abstractmethod
from typing import Dict, List, Optional, Any
from dataclasses import dataclass, asdict
from datetime import datetime
from contextlib import asynccontextmanager
import json
from typing import Union, AsyncIterator
from uuid import UUID
import asyncio


@dataclass
class ConversationMessage:
    """Single message in a conversation."""

    role: str  # "user", "assistant", "system"
    content: str
    timestamp: datetime
    metadata: Optional[Dict[str, Any]] = None

    def __post_init__(self):
        if self.metadata is None:
            self.metadata = {}

    def to_dict(self) -> dict:
        """Convert to dictionary."""
        data = asdict(self)
        data["timestamp"] = self.timestamp.isoformat()
        return data

    @classmethod
    def from_dict(cls, data: dict) -> "ConversationMessage":
        """Create from dictionary."""
        data["timestamp"] = datetime.fromisoformat(data["timestamp"])
        return cls(**data)


@dataclass
class ConversationSession:
    """Complete conversation session with metadata."""

    session_id: str
    user_id: Optional[str]
    messages: List[ConversationMessage]
    created_at: datetime
    updated_at: datetime
    tenant_id: Optional[Union[str, UUID]] = None
    metadata: Optional[Dict[str, Any]] = None
    summary: Optional[str] = None

    def __post_init__(self):
        if self.metadata is None:
            self.metadata = {}

    def add_message(self, message: ConversationMessage):
        """Add message to session."""
        self.messages.append(message)
        self.updated_at = datetime.now()

    def get_recent_messages(self, n: int = 10) -> List[ConversationMessage]:
        """Get n most recent messages."""
        return self.messages[-n:] if self.messages else []

    def get_message_count(self) -> int:
        """Get total message count."""
        return len(self.messages)

    def to_dict(self) -> dict:
        """Convert to dictionary."""
        return {
            "session_id": self.session_id,
            "user_id": self.user_id,
            "tenant_id": str(self.tenant_id) if self.tenant_id is not None else None,
            "messages": [msg.to_dict() for msg in self.messages],
            "created_at": self.created_at.isoformat(),
            "updated_at": self.updated_at.isoformat(),
            "metadata": self.metadata,
            "summary": self.summary,
        }

    @classmethod
    def from_dict(cls, data: dict) -> "ConversationSession":
        """Create from dictionary."""
        data["created_at"] = datetime.fromisoformat(data["created_at"])
        data["updated_at"] = datetime.fromisoformat(data["updated_at"])
        data["messages"] = [
            ConversationMessage.from_dict(msg) for msg in data["messages"]
        ]
        # tenant_id may be stored as a string
        if "tenant_id" in data and data["tenant_id"] is not None:
            data["tenant_id"] = data["tenant_id"]
        return cls(**data)


class SessionOwnershipError(Exception):
    """Raised when a session does not belong to the expected tenant."""


class SessionLockUnavailable(Exception):
    """Raised when a session cannot be locked for a safe update."""


class BaseMemoryStore(ABC):
    """Abstract base class for memory storage backends."""

    @asynccontextmanager
    async def session_lock(
        self, session_id: str, tenant_id: Optional[str] = None
    ) -> AsyncIterator[None]:
        """Serialize read-modify-write updates to a session."""
        yield

    @abstractmethod
    async def save_session(self, session: ConversationSession) -> bool:
        """Save conversation session."""
        pass

    @abstractmethod
    async def load_session(
        self, session_id: str, tenant_id: Optional[str] = None
    ) -> Optional[ConversationSession]:
        """Load conversation session."""
        pass

    @abstractmethod
    async def delete_session(
        self, session_id: str, tenant_id: Optional[str] = None
    ) -> bool:
        """Delete conversation session."""
        pass

    @abstractmethod
    async def list_user_sessions(
        self, user_id: str, limit: int = 10, tenant_id: Optional[str] = None
    ) -> List[ConversationSession]:
        """List sessions for a user."""
        pass

    @abstractmethod
    async def session_exists(
        self, session_id: str, tenant_id: Optional[str] = None
    ) -> bool:
        """Check if session exists."""
        pass


class InMemoryStore(BaseMemoryStore):
    """
    In-memory storage for development and testing.
    Not suitable for production - data lost on restart.
    """

    def __init__(self):
        self._sessions: Dict[str, ConversationSession] = {}
        self._user_sessions: Dict[str, List[str]] = {}  # user_id -> [session_ids]
        self._session_locks: Dict[str, asyncio.Lock] = {}

    @asynccontextmanager
    async def session_lock(
        self, session_id: str, tenant_id: Optional[str] = None
    ) -> AsyncIterator[None]:
        lock = self._session_locks.setdefault(session_id, asyncio.Lock())
        async with lock:
            yield

    async def save_session(self, session: ConversationSession) -> bool:
        """Save session to memory."""
        if not isinstance(session, ConversationSession):
            return False

        existing = self._sessions.get(session.session_id)
        if existing and str(existing.tenant_id) != str(session.tenant_id):
            raise SessionOwnershipError("Session identifier is already in use")

        self._sessions[session.session_id] = session

        # Track user sessions
        if session.user_id:
            if session.user_id not in self._user_sessions:
                self._user_sessions[session.user_id] = []
            if session.session_id not in self._user_sessions[session.user_id]:
                self._user_sessions[session.user_id].append(session.session_id)

        return True

    async def load_session(
        self, session_id: str, tenant_id: Optional[str] = None
    ) -> Optional[ConversationSession]:
        """Load session from memory. If tenant_id provided, enforce ownership."""
        session = self._sessions.get(session_id)
        if not session:
            return None
        if tenant_id is not None and (
            session.tenant_id is None or str(session.tenant_id) != str(tenant_id)
        ):
            raise SessionOwnershipError("Session does not belong to tenant")
        return session

    async def delete_session(
        self, session_id: str, tenant_id: Optional[str] = None
    ) -> bool:
        """Delete session from memory. If tenant_id provided, enforce ownership."""
        if session_id in self._sessions:
            session = self._sessions[session_id]

            if tenant_id is not None and (
                session.tenant_id is None or str(session.tenant_id) != str(tenant_id)
            ):
                raise SessionOwnershipError("Session does not belong to tenant")

            # Remove from user sessions
            if session.user_id and session.user_id in self._user_sessions:
                if session_id in self._user_sessions[session.user_id]:
                    self._user_sessions[session.user_id].remove(session_id)

            del self._sessions[session_id]
            return True
        return False

    async def list_user_sessions(
        self, user_id: str, limit: int = 10, tenant_id: Optional[str] = None
    ) -> List[ConversationSession]:
        """List user sessions, optionally filtered by tenant_id."""
        session_ids = self._user_sessions.get(user_id, [])
        sessions: List[ConversationSession] = []
        for sid in session_ids[-limit:]:
            s = self._sessions.get(sid)
            if not s:
                continue
            if tenant_id is not None and (
                s.tenant_id is None or str(s.tenant_id) != str(tenant_id)
            ):
                continue
            sessions.append(s)

        return sorted(sessions, key=lambda s: s.updated_at, reverse=True)

    async def session_exists(
        self, session_id: str, tenant_id: Optional[str] = None
    ) -> bool:
        """Check if session exists."""
        if tenant_id is not None:
            return await self.load_session(session_id, tenant_id=tenant_id) is not None
        return session_id in self._sessions

    def clear_all(self):
        """Clear all sessions (useful for testing)."""
        self._sessions.clear()
        self._user_sessions.clear()


class RedisStore(BaseMemoryStore):
    """
    Redis-based storage for production use.
    Provides persistence and scalability.
    """

    def __init__(self, redis_url: str, ttl_seconds: int = 86400):
        """
        Initialize Redis store.

        Args:
            redis_url: Redis connection URL
            ttl_seconds: Time-to-live for sessions (default 24 hours)
        """
        self.redis_url = redis_url
        self.ttl_seconds = ttl_seconds
        self._client = None

    @asynccontextmanager
    async def session_lock(
        self, session_id: str, tenant_id: Optional[str] = None
    ) -> AsyncIterator[None]:
        client = await self._get_client()
        owner = str(tenant_id) if tenant_id is not None else "legacy"
        lock = client.lock(
            f"support:session-lock:{owner}:{session_id}",
            timeout=600,
            blocking_timeout=30,
        )
        acquired = await lock.acquire()
        if not acquired:
            raise SessionLockUnavailable("Session is busy; retry the request")
        try:
            yield
        finally:
            await lock.release()

    async def _get_client(self):
        """Get or create Redis client."""
        if self._client is None:
            import redis.asyncio as redis

            self._client = redis.Redis.from_url(
                self.redis_url,
                decode_responses=True,
            )
        return self._client

    async def save_session(self, session: ConversationSession) -> bool:
        """Save session to Redis."""
        if not isinstance(session, ConversationSession):
            raise TypeError("session must be a ConversationSession")
        client = await self._get_client()

        # Serialize session
        session_data = json.dumps(session.to_dict())

        # Save to Redis with TTL. Prefer tenant-scoped keys when tenant_id present.
        if session.tenant_id:
            key = f"tenant:{session.tenant_id}:session:{session.session_id}"
        else:
            key = f"session:{session.session_id}"

        await client.setex(key, self.ttl_seconds, session_data)

        # Track user sessions; members may include tenant prefix for scoping
        if session.user_id:
            member = (
                f"{session.tenant_id}:{session.session_id}"
                if session.tenant_id
                else session.session_id
            )
            await client.sadd(f"user_sessions:{session.user_id}", member)
            await client.expire(f"user_sessions:{session.user_id}", self.ttl_seconds)

        return True

    async def load_session(
        self, session_id: str, tenant_id: Optional[str] = None
    ) -> Optional[ConversationSession]:
        """Load session from Redis. If tenant_id provided, prefer tenant-scoped key."""
        client = await self._get_client()

        data = None
        if tenant_id is not None:
            data = await client.get(f"tenant:{tenant_id}:session:{session_id}")

        if not data:
            data = await client.get(f"session:{session_id}")

        if not data:
            return None

        session_dict = json.loads(data)
        session = ConversationSession.from_dict(session_dict)
        if tenant_id is not None and (
            session.tenant_id is None or str(session.tenant_id) != str(tenant_id)
        ):
            raise SessionOwnershipError("Session does not belong to tenant")
        return session

    async def delete_session(
        self, session_id: str, tenant_id: Optional[str] = None
    ) -> bool:
        """Delete session from Redis. If tenant_id provided, remove tenant-scoped key."""
        client = await self._get_client()

        # Load session to get user_id (prefer tenant-scoped)
        session = await self.load_session(session_id, tenant_id=tenant_id)

        deleted = 0
        if tenant_id:
            deleted = await client.delete(f"tenant:{tenant_id}:session:{session_id}")

        if not deleted:
            deleted = await client.delete(f"session:{session_id}")

        # Remove from user sessions (member may include tenant prefix)
        if session and session.user_id:
            member = (
                f"{session.tenant_id}:{session_id}" if session.tenant_id else session_id
            )
            await client.srem(f"user_sessions:{session.user_id}", member)

        return deleted > 0

    async def list_user_sessions(
        self, user_id: str, limit: int = 10, tenant_id: Optional[str] = None
    ) -> List[ConversationSession]:
        """List user sessions from Redis, optionally filtered by tenant."""
        client = await self._get_client()

        # Get session IDs (members may include tenant prefix)
        session_ids = await client.smembers(f"user_sessions:{user_id}")

        # Load sessions
        sessions: List[ConversationSession] = []
        for sid in session_ids:
            sid_str = sid.decode() if isinstance(sid, bytes) else sid
            if ":" in sid_str:
                tid, sid_only = sid_str.split(":", 1)
                if tenant_id and tid != tenant_id:
                    continue
                session = await self.load_session(
                    sid_only, tenant_id=tid if tenant_id is None else tenant_id
                )
            else:
                if tenant_id:
                    # cannot determine tenant for this member; skip
                    continue
                session = await self.load_session(sid_str)
            if session:
                sessions.append(session)

        sessions.sort(key=lambda s: s.updated_at, reverse=True)
        return sessions[:limit]

    async def session_exists(
        self, session_id: str, tenant_id: Optional[str] = None
    ) -> bool:
        """Check if session exists in Redis. If tenant_id provided, check tenant key first."""
        if tenant_id is not None:
            return await self.load_session(session_id, tenant_id=tenant_id) is not None

        client = await self._get_client()
        return await client.exists(f"session:{session_id}")

    async def close(self):
        """Close Redis connection."""
        if self._client:
            await self._client.aclose()


class FileStore(BaseMemoryStore):
    """
    File-based storage for simple persistence.
    Good for small-scale or development use.
    """

    def __init__(self, storage_dir: str = "./memory_storage"):
        """
        Initialize file store.

        Args:
            storage_dir: Directory to store session files
        """
        self.storage_dir = storage_dir
        self._ensure_directory()

    def _ensure_directory(self):
        """Ensure storage directory exists."""
        import os

        os.makedirs(self.storage_dir, exist_ok=True)
        os.makedirs(f"{self.storage_dir}/sessions", exist_ok=True)
        os.makedirs(f"{self.storage_dir}/users", exist_ok=True)

    def _session_path(self, session_id: str) -> str:
        """Get file path for session."""
        return f"{self.storage_dir}/sessions/{session_id}.json"

    def _user_index_path(self, user_id: str) -> str:
        """Get file path for user session index."""
        return f"{self.storage_dir}/users/{user_id}.json"

    async def save_session(self, session: ConversationSession) -> bool:
        """Save session to file."""
        if not isinstance(session, ConversationSession):
            raise TypeError("session must be a ConversationSession")
        try:
            # Save session. If tenant-scoped, write under tenant folder.
            import os

            if session.tenant_id:
                tenant_dir = f"{self.storage_dir}/tenants/{session.tenant_id}/sessions"
                os.makedirs(tenant_dir, exist_ok=True)
                path = f"{tenant_dir}/{session.session_id}.json"
            else:
                path = self._session_path(session.session_id)

            with open(path, "w") as f:
                json.dump(session.to_dict(), f, indent=2)

            # Update user index (member may include tenant prefix)
            if session.user_id:
                member = (
                    f"{session.tenant_id}:{session.session_id}"
                    if session.tenant_id
                    else session.session_id
                )
                await self._update_user_index(session.user_id, member)

            return True
        except Exception:
            return False

    async def load_session(
        self, session_id: str, tenant_id: Optional[str] = None
    ) -> Optional[ConversationSession]:
        """Load session from file."""
        try:
            # Try tenant-scoped path first when tenant_id provided
            if tenant_id:
                path = (
                    f"{self.storage_dir}/tenants/{tenant_id}/sessions/{session_id}.json"
                )
                with open(path, "r") as f:
                    data = json.load(f)
                session = ConversationSession.from_dict(data)
                if session.tenant_id is None or str(session.tenant_id) != str(
                    tenant_id
                ):
                    raise SessionOwnershipError("Session does not belong to tenant")
                return session

            # Fallback to legacy path
            with open(self._session_path(session_id), "r") as f:
                data = json.load(f)
            return ConversationSession.from_dict(data)
        except FileNotFoundError:
            return None

    async def delete_session(
        self, session_id: str, tenant_id: Optional[str] = None
    ) -> bool:
        """Delete session file."""
        import os

        try:
            session = await self.load_session(session_id, tenant_id=tenant_id)

            # Delete file (tenant-scoped first)
            if tenant_id:
                path = (
                    f"{self.storage_dir}/tenants/{tenant_id}/sessions/{session_id}.json"
                )
                if os.path.exists(path):
                    os.remove(path)
            else:
                legacy = self._session_path(session_id)
                if os.path.exists(legacy):
                    os.remove(legacy)

            # Update user index
            if session and session.user_id:
                # member may include tenant prefix
                if session.tenant_id:
                    member = f"{session.tenant_id}:{session_id}"
                else:
                    member = session_id
                await self._remove_from_user_index(session.user_id, member)

            return True
        except FileNotFoundError:
            return False

    async def list_user_sessions(
        self, user_id: str, limit: int = 10, tenant_id: Optional[str] = None
    ) -> List[ConversationSession]:
        """List user sessions from files, optionally filtered by tenant."""
        try:
            with open(self._user_index_path(user_id), "r") as f:
                session_ids = json.load(f)
        except FileNotFoundError:
            return []

        # Load sessions
        sessions: List[ConversationSession] = []
        for sid in session_ids[-limit:]:
            # sid may be member with tenant prefix
            if isinstance(sid, str) and ":" in sid:
                tid, sid_only = sid.split(":", 1)
                if tenant_id and tid != tenant_id:
                    continue
                session = await self.load_session(sid_only, tenant_id=tid)
            else:
                if tenant_id:
                    # unknown tenant for this entry; skip
                    continue
                session = await self.load_session(sid)
            if session:
                sessions.append(session)

        return sorted(sessions, key=lambda s: s.updated_at, reverse=True)

    async def session_exists(
        self, session_id: str, tenant_id: Optional[str] = None
    ) -> bool:
        """Check if session file exists."""
        if tenant_id is not None:
            return await self.load_session(session_id, tenant_id=tenant_id) is not None

        import os

        return os.path.exists(self._session_path(session_id))

    async def _update_user_index(self, user_id: str, session_id: str):
        """Update user session index."""
        try:
            with open(self._user_index_path(user_id), "r") as f:
                session_ids = json.load(f)
        except FileNotFoundError:
            session_ids = []

        if session_id not in session_ids:
            session_ids.append(session_id)

        with open(self._user_index_path(user_id), "w") as f:
            json.dump(session_ids, f)

    async def _remove_from_user_index(self, user_id: str, session_id: str):
        """Remove session from user index."""
        try:
            with open(self._user_index_path(user_id), "r") as f:
                session_ids = json.load(f)
            if session_id in session_ids:
                session_ids.remove(session_id)

            with open(self._user_index_path(user_id), "w") as f:
                json.dump(session_ids, f)
        except FileNotFoundError:
            pass
