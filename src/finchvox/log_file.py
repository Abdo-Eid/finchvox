"""A small server log file in the data folder, for short-term debugging.

The audit log is the long-term record of who did what. This file only answers
"what just happened?": INFO and above, at most three files of 1 MB, nothing
older than 24 hours. It is written only by a running server (`UnifiedServer.run`),
never by an agent process that imports finchvox.
"""

import logging
import sys
import time
from pathlib import Path

from loguru import logger

LOG_FILE = Path("logs") / "finchvox.log"
MAX_BYTES = 1024 * 1024
KEEP_OLDER_FILES = 2
MAX_AGE_SECONDS = 24 * 60 * 60
_FILE_ONLY = "finchvox_log_file_only"


class _Rotation:
    """Start a new file at 1 MB, or once the current one has been open for 24 hours."""

    def __init__(self):
        self.file = None
        self.opened = 0.0

    def __call__(self, message, file):
        if file is not self.file:
            self.file, self.opened = file, time.time()
        file.seek(0, 2)
        return file.tell() + len(message) > MAX_BYTES or time.time() - self.opened > MAX_AGE_SECONDS


def _retain(older_files):
    """Keep the two newest older files, and none older than 24 hours."""
    now = time.time()
    newest_first = sorted(older_files, key=lambda path: Path(path).stat().st_mtime, reverse=True)
    for index, path in enumerate(newest_first):
        if index >= KEEP_OLDER_FILES or now - Path(path).stat().st_mtime > MAX_AGE_SECONDS:
            Path(path).unlink(missing_ok=True)


def prune(data_dir: Path, *, include_current: bool = False) -> None:
    """Remove files past 24 hours even when nothing was logged to trigger a rotation.

    The file being written is left alone while the server runs; at startup, before
    it is opened, a current file last written more than 24 hours ago is removed too.
    """
    path = data_dir / LOG_FILE
    _retain([str(file) for file in path.parent.glob(f"{path.stem}.*{path.suffix}")])
    if include_current and path.exists() and time.time() - path.stat().st_mtime > MAX_AGE_SECONDS:
        path.unlink(missing_ok=True)


def _format(record) -> str:
    source = record["extra"].get("source") or f"{record['name']}:{record['function']}:{record['line']}"
    exception = "\n{exception}" if record["exception"] else ""
    return "{time:YYYY-MM-DD HH:mm:ss.SSS} | {level: <8} | " + source.replace("{", "{{").replace("}", "}}") + \
        " - {message}" + exception + "\n"


class _ToLogFile(logging.Handler):
    """Copy uvicorn's lines (startup, errors, redacted requests) into the file only;
    uvicorn keeps printing them to the terminal itself."""

    def emit(self, record):
        level = record.levelname if record.levelname in {"DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"} else (
            record.levelno
        )
        logger.bind(**{_FILE_ONLY: True, "source": record.name}).opt(exception=record.exc_info).log(
            level, record.getMessage(),
        )


def open_log_file(data_dir: Path) -> None:
    prune(data_dir, include_current=True)
    path = data_dir / LOG_FILE
    path.parent.mkdir(parents=True, exist_ok=True)
    # Loguru's default terminal handler would also print the copied uvicorn
    # lines a second time, so replace it with one that skips them.
    try:
        logger.remove(0)
    except ValueError:
        pass
    else:
        logger.add(sys.stderr, filter=lambda record: _FILE_ONLY not in record["extra"])
    logger.add(path, level="INFO", format=_format, rotation=_Rotation(), retention=_retain, encoding="utf-8")


def forward_uvicorn() -> None:
    """Call after uvicorn.Config, which replaces its loggers' handlers, and after
    the access-log redaction filter is in place (filters run before handlers)."""
    # Uvicorn logs server messages on uvicorn.error and requests on uvicorn.access.
    # They are siblings, so a record reaches one forwarder even if one propagates.
    for name in ("uvicorn.error", "uvicorn.access"):
        target = logging.getLogger(name)
        if not any(isinstance(handler, _ToLogFile) for handler in target.handlers):
            target.addHandler(_ToLogFile())
