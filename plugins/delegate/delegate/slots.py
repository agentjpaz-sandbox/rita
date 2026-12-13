"""Concurrency cap for delegated runs, per session. A full cap refuses; nothing queues."""

from __future__ import annotations

import fcntl
import hashlib
import os
from pathlib import Path

DEFAULT_CAP = 2
MAX_CAP = 16


class SlotRefused(Exception):
    def __init__(self, session: str, cap: int, source: str):
        self.session, self.cap, self.source = session, cap, source
        super().__init__(f"delegate slots are full for session {session}: cap {cap} ({source}); a full cap refuses, it does not queue")


def resolve_cap(requested, *, operator: dict | None = None, session: str = "", now: float = 0.0) -> tuple[int, str]:
    """(cap, where it came from). An operator entry, per session then default, wins while it has
    not expired; then the caller's request; then the default. Always clamped to 0..MAX_CAP. A
    value that is not a whole number is ignored, not guessed at."""

    def whole(value) -> int | None:
        return max(0, min(MAX_CAP, value)) if isinstance(value, int) and not isinstance(value, bool) else None

    if isinstance(operator, dict):
        expires = operator.get("expires_at")
        live = not isinstance(expires, (int, float)) or expires > now
        if live:
            sessions = operator.get("sessions")
            if isinstance(sessions, dict) and whole(sessions.get(session)) is not None:
                return whole(sessions[session]), "operator, this session"
            if whole(operator.get("default")) is not None:
                return whole(operator["default"]), "operator default"
    if whole(requested) is not None:
        return whole(requested), "profile"
    return DEFAULT_CAP, "default"


class Slot:
    def __init__(self, handle, index: int, path: Path):
        self._handle, self.index, self.path = handle, index, path

    def release(self) -> None:
        if self._handle is not None:
            try:
                fcntl.flock(self._handle, fcntl.LOCK_UN)
            finally:
                self._handle.close()
                self._handle = None

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.release()


class SlotPool:
    """`cap` lock files per session; holding a slot is holding an exclusive flock on one. The
    kernel releases the lock when the holder dies, so a crash never leaks a slot."""

    def __init__(self, state_dir: Path, session: str, cap: int, source: str = "default"):
        if not session:
            raise ValueError("a session identity is required")
        self.session, self.cap, self.source = session, max(0, min(MAX_CAP, int(cap))), source
        self.dir = Path(state_dir) / "slots" / hashlib.sha256(session.encode()).hexdigest()[:32]

    def acquire(self) -> Slot:
        self.dir.mkdir(parents=True, exist_ok=True)
        for index in range(self.cap):
            path = self.dir / f"slot-{index}.lock"
            handle = open(path, "a+")
            try:
                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError:
                handle.close()
                continue
            handle.seek(0)
            handle.truncate()
            handle.write(str(os.getpid()))
            handle.flush()
            return Slot(handle, index, path)
        raise SlotRefused(self.session, self.cap, self.source)
