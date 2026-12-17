from collections import OrderedDict
from copy import deepcopy
from dataclasses import dataclass
from json import dumps
from threading import RLock
from time import monotonic

from core.token_count import count_tokens

IDLE_TTL_SECONDS = 30 * 60
MAX_LIFETIME_SECONDS = 24 * 60 * 60
MAX_CACHED_TASKS = 50
MAX_TASK_MEMORY_TOKENS = 8192
MAX_WORKING_MEMORY_TOKENS = 2048
MAX_CACHED_SESSIONS = 100


@dataclass
class _MemoryEntry:
    value: dict
    created_at: float
    last_access: float


class TaskMemory:
    """Bounded, process-local cache of active task state; SQLite remains canonical."""

    def __init__(self, max_entries: int, token_limit: int) -> None:
        self._entries: OrderedDict[str, _MemoryEntry] = OrderedDict()
        self._lock = RLock()
        self._max_entries = max_entries
        self._token_limit = token_limit

    def _expired(self, entry: _MemoryEntry, now: float) -> bool:
        return (
            now - entry.last_access >= IDLE_TTL_SECONDS
            or now - entry.created_at >= MAX_LIFETIME_SECONDS
        )

    def _prune_expired(self, now: float) -> None:
        expired = [
            key for key, entry in self._entries.items()
            if self._expired(entry, now)
        ]
        for key in expired:
            self._entries.pop(key, None)

    def put(self, task_id: str, value: dict) -> None:
        now = monotonic()
        token_count = count_tokens(dumps(value, ensure_ascii=False, default=str))
        with self._lock:
            self._prune_expired(now)
            previous = self._entries.pop(task_id, None)
            if token_count > self._token_limit:
                return
            created_at = previous.created_at if previous else now
            self._entries[task_id] = _MemoryEntry(
                value=deepcopy(value), created_at=created_at, last_access=now
            )
            while len(self._entries) > self._max_entries:
                self._entries.popitem(last=False)

    def get(self, task_id: str) -> dict | None:
        now = monotonic()
        with self._lock:
            entry = self._entries.get(task_id)
            if entry is None:
                self._prune_expired(now)
                return None
            if self._expired(entry, now):
                self._entries.pop(task_id, None)
                return None
            entry.last_access = now
            self._entries.move_to_end(task_id)
            return deepcopy(entry.value)


task_memory = TaskMemory(
    max_entries=MAX_CACHED_TASKS,
    token_limit=MAX_TASK_MEMORY_TOKENS,
)
working_memory = TaskMemory(
    max_entries=MAX_CACHED_SESSIONS,
    token_limit=MAX_WORKING_MEMORY_TOKENS,
)
