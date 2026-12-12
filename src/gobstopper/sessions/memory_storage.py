# src/gobstopper/sessions/memory_storage.py
import time
from collections import OrderedDict
from typing import Dict, Any, Optional, Tuple

from .storage import AsyncBaseSessionStorage, SESSION_EXPIRATION_TIME, is_valid_session_id


class MemorySessionStorage(AsyncBaseSessionStorage):
    """
    Bounded in-memory session storage backend for development and testing.
    This storage is volatile and will be cleared when the application restarts.
    """

    def __init__(self, ttl: int = SESSION_EXPIRATION_TIME, max_sessions: int = 10_000):
        self._sessions: OrderedDict[str, Tuple[Dict[str, Any], float]] = OrderedDict()
        self.ttl = ttl
        self.max_sessions = max(1, int(max_sessions))

    async def load(self, session_id: str) -> Optional[Dict[str, Any]]:
        if not is_valid_session_id(session_id):
            return None
        session = self._sessions.get(session_id)
        if not session:
            return None

        data, expires_at = session
        if time.time() > expires_at:
            await self.delete(session_id)
            return None

        self._sessions.move_to_end(session_id)
        return data

    async def save(self, session_id: str, data: Dict[str, Any]) -> None:
        if not is_valid_session_id(session_id):
            raise ValueError("Invalid session_id")
        expires_at = time.time() + self.ttl
        self._sessions[session_id] = (data, expires_at)
        self._sessions.move_to_end(session_id)

        if len(self._sessions) > self.max_sessions:
            await self.cleanup()
            while len(self._sessions) > self.max_sessions:
                self._sessions.popitem(last=False)

    async def delete(self, session_id: str) -> None:
        self._sessions.pop(session_id, None)

    async def cleanup(self) -> None:
        now = time.time()
        expired_sessions = [
            sid for sid, (_, expires_at) in self._sessions.items() if now > expires_at
        ]
        for sid in expired_sessions:
            self._sessions.pop(sid, None)
