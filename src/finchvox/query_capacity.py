"""Admission control shared by HTTP and MCP reads of saved calls.

Questions and assistant reads run on the same worker threads that check upload
keys, so a few at a time keeps voice-agent uploads moving.
"""

from collections import Counter
from contextlib import contextmanager
from threading import Lock

SERVER_LIMIT = 4
ACCOUNT_LIMIT = 2


class QueryBusy(Exception):
    message = "Finchvox is busy with other questions and call reads. Retry in a few seconds."


class QueryCapacity:
    def __init__(self):
        self._lock = Lock()
        self._accounts: Counter[str] = Counter()
        self._total = 0

    @contextmanager
    def slot(self, account: str):
        """Hold one of the server's slots, counted by account, not by key."""
        with self._lock:
            if self._total >= SERVER_LIMIT or self._accounts[account] >= ACCOUNT_LIMIT:
                raise QueryBusy
            self._accounts[account] += 1
            self._total += 1
        try:
            yield
        finally:
            with self._lock:
                self._total -= 1
                self._accounts[account] -= 1
                if not self._accounts[account]:
                    del self._accounts[account]
