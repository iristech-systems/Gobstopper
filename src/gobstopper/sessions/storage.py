"""
Session storage backends for Gobstopper
"""
import abc
import os
import re
import tempfile
import msgspec
import time
from pathlib import Path
from typing import Optional, Dict, Any, Awaitable

SESSION_EXPIRATION_TIME = 3600 * 24 * 7  # 1 week

# Strict session ID format: URL-safe base64 / hex / UUID tokens only.
# Rejects path separators, '..', null bytes, whitespace, and control chars.
_SESSION_ID_RE = re.compile(r"^[A-Za-z0-9_-]{16,128}$")


def is_valid_session_id(session_id: Any) -> bool:
    """Return True if *session_id* is a safe, well-formed session identifier."""
    return isinstance(session_id, str) and bool(_SESSION_ID_RE.fullmatch(session_id))

class BaseSessionStorage(abc.ABC):
    """Abstract base class for session storage."""

    @abc.abstractmethod
    def load(self, session_id: str) -> Optional[Dict[str, Any]]:
        """Load a session from storage."""
        raise NotImplementedError

    @abc.abstractmethod
    def save(self, session_id: str, data: Dict[str, Any]):
        """Save a session to storage."""
        raise NotImplementedError

    @abc.abstractmethod
    def delete(self, session_id: str):
        """Delete a session from storage."""
        raise NotImplementedError

    @abc.abstractmethod
    def cleanup(self):
        """Clean up expired sessions."""
        raise NotImplementedError


class AsyncBaseSessionStorage(abc.ABC):
    @abc.abstractmethod
    async def load(self, session_id: str) -> Optional[Dict[str, Any]]: ...
    @abc.abstractmethod
    async def save(self, session_id: str, data: Dict[str, Any]) -> None: ...
    @abc.abstractmethod
    async def delete(self, session_id: str) -> None: ...
    async def cleanup(self) -> None: ...

# Utility for middleware
async def maybe_await(result):
    if hasattr(result, "__await__"):
        return await result
    return result


class FileSessionStorage(BaseSessionStorage):
    """File-based session storage using msgspec (JSON) for security."""

    def __init__(self, directory: Path):
        self.directory = Path(directory)
        self.directory.mkdir(parents=True, exist_ok=True)
        self._base_dir = self.directory.resolve()

    def _safe_path(self, session_id: str) -> Optional[Path]:
        if not is_valid_session_id(session_id):
            return None
        candidate = (self._base_dir / session_id).resolve()
        if not candidate.is_relative_to(self._base_dir) or candidate == self._base_dir:
            return None
        return candidate

    def load(self, session_id: str) -> Optional[Dict[str, Any]]:
        """Load session data from a file."""
        filepath = self._safe_path(session_id)
        if filepath is None or not filepath.is_file():
            return None

        try:
            with open(filepath, 'rb') as f:
                data = f.read()
                session_data = msgspec.json.decode(data)

            if not isinstance(session_data, dict):
                return None

            expires_at = session_data.get('expires_at')
            if not isinstance(expires_at, (int, float)):
                return None

            if expires_at < time.time():
                self.delete(session_id)
                return None

            payload = session_data.get('data')
            return payload if isinstance(payload, dict) else None
        except (msgspec.DecodeError, FileNotFoundError, OSError):
            # Explicit invalidation is safer than pickle fallback
            return None

    def save(self, session_id: str, data: Dict[str, Any]):
        """Save session data atomically with restrictive file permissions."""
        filepath = self._safe_path(session_id)
        if filepath is None:
            raise ValueError("Invalid session_id")
        session_data = {
            'data': data,
            'expires_at': time.time() + SESSION_EXPIRATION_TIME
        }
        encoded = msgspec.json.encode(session_data)
        fd, tmp_path = tempfile.mkstemp(prefix=".sess_", dir=str(self._base_dir))
        try:
            os.chmod(tmp_path, 0o600)
            with os.fdopen(fd, 'wb') as f:
                f.write(encoded)
            os.replace(tmp_path, filepath)
        except Exception:
            try:
                os.unlink(tmp_path)
            except OSError:
                pass
            raise

    def delete(self, session_id: str):
        """Delete a session file."""
        filepath = self._safe_path(session_id)
        if filepath is not None and filepath.is_file():
            try:
                filepath.unlink()
            except FileNotFoundError:
                pass

    def cleanup(self):
        """Remove expired session files."""
        now = time.time()
        for filepath in self._base_dir.iterdir():
            if not filepath.is_file() or filepath.name.startswith(".sess_"):
                continue
            try:
                with open(filepath, 'rb') as f:
                    data = f.read()
                    session_data = msgspec.json.decode(data)

                expires_at = session_data.get('expires_at') if isinstance(session_data, dict) else None
                if not isinstance(expires_at, (int, float)) or expires_at < now:
                    filepath.unlink()
            except Exception:
                # Corrupt or invalid session file
                try:
                    filepath.unlink()
                except Exception:
                    pass

