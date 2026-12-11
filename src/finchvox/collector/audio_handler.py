"""
Audio handler for storing conversation audio chunks.

This module provides the AudioHandler class which manages the storage of
audio chunks and their associated metadata, organized by trace ID.
"""

import json
import tempfile
from collections.abc import Callable
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Protocol

from loguru import logger
from starlette.concurrency import run_in_threadpool

from finchvox.audio_utils import find_finalized_audio
from finchvox.collector.config import (
    get_session_audio_dir,
)
from finchvox.livekit_report import load_livekit_report, timestamp_to_unix_nano
from finchvox.session_lock import session_write_lock


class RecordingTooLargeError(Exception):
    """The uploaded recording is over the size limit."""


class DeletedRecordingError(FileNotFoundError):
    """A late chunk belongs to a deleted call."""


class _AsyncReadable(Protocol):
    async def read(self, size: int = -1) -> bytes: ...


def _report_start(report: dict | None) -> int | None:
    start = timestamp_to_unix_nano((report or {}).get("audio_recording_started_at"))
    return start if start > 0 else None


def _read_recording_start(session_dir: Path) -> int | None:
    try:
        return json.loads((session_dir / "recording_start.json").read_text(encoding="utf-8"))
    except FileNotFoundError:
        return _report_start(load_livekit_report(session_dir))


def recording_start(session_dir: Path) -> int | None:
    with session_write_lock(session_dir):
        if find_finalized_audio(session_dir):
            return _read_recording_start(session_dir)
    return None


@asynccontextmanager
async def stage_final_recording(
    directory: Path, upload: _AsyncReadable, extension: str, max_bytes: int,
):
    await run_in_threadpool(directory.mkdir, parents=True, exist_ok=True)
    temp_file = tempfile.NamedTemporaryFile(  # noqa: SIM115 - closed before publishing on Windows
        dir=directory, prefix=".audio-", suffix=extension, delete=False
    )
    temp_path = Path(temp_file.name)
    try:
        total = 0
        with temp_file:
            while chunk := await upload.read(1024 * 1024):
                total += len(chunk)
                if total > max_bytes:
                    raise RecordingTooLargeError(f"Finalized audio file exceeds {max_bytes} byte limit")
                await run_in_threadpool(temp_file.write, chunk)
        yield temp_path, total
    finally:
        temp_path.unlink(missing_ok=True)


class AudioHandler:
    """Handles writing audio chunks to organized directory structure."""

    def __init__(self, data_dir: Path, *, is_deleted: Callable[[str], bool] | None = None):
        """
        Initialize audio handler.

        Args:
            data_dir: Base data directory (e.g., ~/.finchvox)
        """
        self.data_dir = data_dir
        self.is_deleted = is_deleted

    async def save_audio_chunk(
        self,
        trace_id: str,
        chunk_number: int,
        audio_data: bytes,
        metadata: dict,
    ) -> Path | None:
        """
        Save audio chunk with metadata.

        Directory structure:
        data_dir/
          sessions/
            {session_id}/
              audio/
                chunk_0000.wav
                chunk_0000.json
                chunk_0001.wav
                chunk_0001.json

        Args:
            trace_id: OpenTelemetry trace ID (32 hex chars)
            chunk_number: Sequential chunk number
            audio_data: Raw audio file bytes
            metadata: Dictionary containing chunk metadata

        Returns:
            Path to saved audio file, or None if save failed
        """
        return await run_in_threadpool(
            self._write_chunk, trace_id, chunk_number, audio_data, metadata
        )

    def _write_chunk(
        self, trace_id: str, chunk_number: int, audio_data: bytes, metadata: dict
    ) -> Path | None:
        try:
            # Validate trace_id format
            if not self._is_valid_trace_id(trace_id):
                logger.error(f"Invalid trace_id format: {trace_id}")
                return None

            # Create trace-specific audio directory
            trace_audio_dir = get_session_audio_dir(self.data_dir, trace_id)

            # Generate filenames with zero-padded chunk number
            audio_file = trace_audio_dir / f"chunk_{chunk_number:04d}.wav"
            metadata_file = trace_audio_dir / f"chunk_{chunk_number:04d}.json"

            with session_write_lock(trace_audio_dir.parent):
                if self.is_deleted is not None and self.is_deleted(trace_id):
                    raise DeletedRecordingError(trace_id)
                trace_audio_dir.mkdir(exist_ok=True, parents=True)
                audio_file.write_bytes(audio_data)
                metadata_file.write_text(json.dumps(metadata, indent=2), encoding="utf-8")

            logger.info(
                f"Saved audio chunk {chunk_number} for trace {trace_id[:8]}... "
                f"({len(audio_data)} bytes)"
            )

            return audio_file

        except DeletedRecordingError:
            raise
        except OSError as e:
            # Disk full, permission denied, etc.
            logger.exception(
                f"Failed to save audio chunk {chunk_number} for trace {trace_id[:8]}...: {e}"
            )
            return None
        except (TypeError, ValueError) as e:
            # Metadata that cannot be serialized to JSON
            logger.exception(
                f"Unexpected error saving audio chunk {chunk_number} "
                f"for trace {trace_id[:8]}...: {e}"
            )
            return None

    def _is_valid_trace_id(self, trace_id: str) -> bool:
        """
        Validate trace_id format.

        Args:
            trace_id: Trace ID to validate

        Returns:
            True if valid (32 hex chars), False otherwise
        """
        if len(trace_id) != 32:
            return False
        try:
            int(trace_id, 16)  # Validate it's hexadecimal
            return True
        except ValueError:
            return False

    def get_session_audio_dir(self, trace_id: str) -> Path:
        """
        Get directory path for a trace's audio files.

        Args:
            trace_id: OpenTelemetry trace ID

        Returns:
            Path to trace-specific audio directory
        """
        return get_session_audio_dir(self.data_dir, trace_id)

    def list_chunks(self, trace_id: str) -> list[Path]:
        """
        List all audio chunks for a trace.

        Args:
            trace_id: OpenTelemetry trace ID

        Returns:
            Sorted list of audio file paths for the trace
        """
        trace_dir = self.get_session_audio_dir(trace_id)
        if not trace_dir.exists():
            return []
        return sorted(trace_dir.glob("chunk_*.wav"))
