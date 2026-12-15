"""Pluggable Single-Test Mutex abstraction (in-memory now, Redis distributed lock ready)."""

from __future__ import annotations

import threading
from typing import Protocol, runtime_checkable


@runtime_checkable
class ExecutionLock(Protocol):
    """Mutex interface preventing concurrent stress test runs on the same target cluster."""

    def acquire(self, owner_id: str, timeout_sec: float = 0.0) -> bool:
        """Attempt to acquire exclusive execution lock for `owner_id`."""

    def release(self, owner_id: str) -> None:
        """Release the exclusive lock held by `owner_id`."""

    def current_owner(self) -> str | None:
        """Return the active lock owner ID, or None if unlocked."""


class InMemoryExecutionLock:
    """Process-local thread-safe execution mutex for single-worker FastAPI deployments."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._owner: str | None = None

    def acquire(self, owner_id: str, timeout_sec: float = 0.0) -> bool:
        acquired = self._lock.acquire(blocking=timeout_sec > 0, timeout=timeout_sec) if timeout_sec > 0 else self._lock.acquire(blocking=False)
        if not acquired:
            return False
        self._owner = owner_id
        return True

    def release(self, owner_id: str) -> None:
        if self._owner == owner_id:
            self._owner = None
        if self._lock.locked():
            self._lock.release()

    def current_owner(self) -> str | None:
        return self._owner

