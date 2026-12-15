"""The short-term server log file in the data folder."""

import logging
import os
import secrets
import sys
import time

import pytest
from loguru import logger

from finchvox import log_file
from finchvox.shared_routes import RedactAccessLog


@pytest.fixture
def log_folder(tmp_path):
    """Open the log file as the CLI server does, then restore loguru's default output."""
    yield tmp_path
    logger.remove()
    logger.add(sys.stderr)
    for name in ("uvicorn.error", "uvicorn.access"):
        target = logging.getLogger(name)
        for handler in [item for item in target.handlers if isinstance(item, log_file._ToLogFile)]:
            target.removeHandler(handler)


def age(path, seconds):
    then = time.time() - seconds
    os.utime(path, (then, then))


def test_retention_keeps_two_older_files_and_nothing_past_a_day(tmp_path):
    files = []
    for index in range(4):
        path = tmp_path / f"finchvox.2026-12-15_0{index}.log"
        path.write_text("x", encoding="utf-8")
        age(path, 60 * (4 - index))  # index 3 is the newest
        files.append(path)
    log_file._retain([str(path) for path in files])
    assert sorted(path.name for path in tmp_path.iterdir()) == [files[2].name, files[3].name]

    age(files[3], log_file.MAX_AGE_SECONDS + 60)
    log_file._retain([str(files[2]), str(files[3])])
    assert [path.name for path in tmp_path.iterdir()] == [files[2].name]


def test_prune_leaves_the_file_being_written_until_startup(tmp_path):
    folder = tmp_path / "logs"
    folder.mkdir()
    current = folder / "finchvox.log"
    current.write_text("old", encoding="utf-8")
    age(current, log_file.MAX_AGE_SECONDS + 60)
    log_file.prune(tmp_path)
    assert current.exists()
    log_file.prune(tmp_path, include_current=True)
    assert not current.exists()


def test_rotation_starts_a_new_file_at_one_megabyte_or_a_day(tmp_path, monkeypatch):
    rotation = log_file._Rotation()
    with (tmp_path / "finchvox.log").open("w+", encoding="utf-8") as file:
        file.write("a" * (log_file.MAX_BYTES - 10))
        assert not rotation("short line\n"[:5], file)
        assert rotation("a line that crosses the limit\n", file)
    with (tmp_path / "other.log").open("w+", encoding="utf-8") as file:
        assert not rotation("x", file)
        monkeypatch.setattr(log_file.time, "time", lambda: rotation.opened + log_file.MAX_AGE_SECONDS + 1)
        assert rotation("x", file)


def test_server_messages_and_redacted_requests_reach_the_file(log_folder, monkeypatch):
    log_file.open_log_file(log_folder)
    access = logging.getLogger("uvicorn.access")
    # uvicorn.Config sets these up in the real server: INFO level and the redaction filter.
    # setLevel, not assigning .level: logging caches level checks and only setLevel clears them.
    previous_level = access.level
    access.setLevel(logging.INFO)
    monkeypatch.setattr(access, "filters", [*access.filters])  # restored afterwards
    access.addFilter(RedactAccessLog())
    log_file.forward_uvicorn()
    log_file.forward_uvicorn()  # a second listener start must not duplicate lines
    token = secrets.token_urlsafe(24)
    try:
        logger.debug("synthetic debug detail")
        logger.info("synthetic recording attached")
        access.info(
            '%s - "%s %s HTTP/%s" %d', "127.0.0.1:1", "POST",
            f"/ingest/livekit/{token}/observability/traces/otlp/v0", "1.1", 200,
        )
        logger.complete()
    finally:
        access.setLevel(previous_level)

    text = (log_folder / log_file.LOG_FILE).read_text(encoding="utf-8")
    assert "synthetic recording attached" in text
    assert "synthetic debug detail" not in text  # INFO and above only
    assert "/ingest/livekit/[redacted]/observability/traces/otlp/v0" in text
    assert token not in text
    assert text.count("/ingest/livekit/[redacted]") == 1
    assert "| uvicorn.access - " in text
