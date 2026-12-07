"""Coordinate writes and archive replacement inside the unified server."""

from pathlib import Path
from threading import RLock

_session_locks = tuple(RLock() for _ in range(64))


def session_write_lock(session_dir: Path):
    # A fixed number of locks avoids retaining one lock per saved call forever.
    # Case-fold the ID so two spellings cannot bypass the lock on Windows.
    return _session_locks[hash(session_dir.name.casefold()) % len(_session_locks)]
