"""
Audio handler for storing conversation audio chunks.

This module provides the AudioHandler class which manages the storage of
audio chunks and their associated metadata, organized by trace ID.
"""

import json
import os
import shutil
import tempfile
from pathlib import Path
from typing import Protocol

from loguru import logger
from starlette.concurrency import run_in_threadpool

from finchvox.audio_utils import find_finalized_audio
from finchvox.collector.config import (
    FINALIZED_AUDIO_EXTENSIONS,
    get_session_audio_dir,
    get_session_dir,
)
from finchvox.livekit_report import load_livekit_report, timestamp_to_unix_nano
from finchvox.session_lock import session_write_lock


class RecordingTooLargeError(Exception):
    """The uploaded recording is over the size limit."""


class RecordingInUseError(Exception):
    """The current recording is open, for example being played, so it cannot be replaced."""


class _AsyncReadable(Protocol):
    async def read(self, size: int = -1) -> bytes: ...


def _write_json(path: Path, value: object) -> None:
    handle = tempfile.NamedTemporaryFile(  # noqa: SIM115 - closed before publishing on Windows
        mode="w", encoding="utf-8", dir=path.parent, prefix=".recording-", delete=False
    )
    staged = Path(handle.name)
    try:
        with handle:
            json.dump(value, handle)
        staged.replace(path)
    finally:
        staged.unlink(missing_ok=True)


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


def _preserve_recording_start(session_dir: Path) -> None:
    path = session_dir / "recording_start.json"
    if not path.exists() and find_finalized_audio(session_dir):
        _write_json(path, _read_recording_start(session_dir))


def publish_livekit_report(destination: Path, report: dict) -> None:
    with session_write_lock(destination.parent):
        destination.parent.mkdir(parents=True, exist_ok=True)
        if destination.exists():
            _preserve_recording_start(destination.parent)
        _write_json(destination, report)


class AudioHandler:
    """Handles writing audio chunks to organized directory structure."""

    def __init__(self, data_dir: Path):
        """
        Initialize audio handler.

        Args:
            data_dir: Base data directory (e.g., ~/.finchvox)
        """
        self.data_dir = data_dir

    async def save_final_recording(
        self,
        trace_id: str,
        upload: _AsyncReadable,
        extension: str,
        max_bytes: int,
    ) -> int:
        """Save a session's recording, replacing any earlier one only when complete.

        The upload goes to a unique, dot-prefixed temp file beside the session folders,
        then is renamed into place in one step. A failure at any point deletes the
        temp file and leaves the previous recording untouched.

        A recording in another format is moved aside and restored if publishing
        the new file fails.

        Returns:
            The size of the saved recording in bytes.

        Raises:
            RecordingTooLargeError: The upload is over max_bytes.
            RecordingInUseError: The current recording is open and cannot be replaced.
        """
        session_dir = get_session_dir(self.data_dir, trace_id)
        session_dir.parent.mkdir(parents=True, exist_ok=True)
        destination = session_dir / f"audio{extension}"

        temp_file = tempfile.NamedTemporaryFile(  # noqa: SIM115 - closed below, then renamed or deleted
            dir=session_dir.parent, prefix=".audio-", suffix=extension, delete=False
        )
        temp_path = Path(temp_file.name)
        try:
            total = 0
            with temp_file:
                while chunk := await upload.read(1024 * 1024):
                    total += len(chunk)
                    if total > max_bytes:
                        raise RecordingTooLargeError(
                            f"Finalized audio file exceeds {max_bytes} byte limit"
                        )
                    temp_file.write(chunk)
            await run_in_threadpool(self.install_final_recording, temp_path, destination)
        except BaseException:
            temp_path.unlink(missing_ok=True)
            raise

        return total

    @classmethod
    def install_final_recording(
        cls, staged: Path, destination: Path, *, report: dict | None = None
    ) -> None:
        """Move an already-written recording into its session (same filesystem)."""
        try:
            session_dir = destination.parent
            with session_write_lock(session_dir):
                session_dir.mkdir(parents=True, exist_ok=True)
                start_file = session_dir / "recording_start.json"
                previous_start = _read_recording_start(session_dir)
                if report is None:
                    report = load_livekit_report(session_dir)
                next_start = _report_start(report)
                if next_start != previous_start:
                    _write_json(start_file, next_start)
                try:
                    cls._publish_recording(staged, destination)
                except OSError:
                    if next_start != previous_start:
                        _write_json(start_file, previous_start)
                    raise
        except PermissionError as e:
            raise RecordingInUseError(
                "The current recording is in use, for example being played. "
                "Retry the upload once it is closed."
            ) from e

    @staticmethod
    def _publish_recording(staged: Path, destination: Path) -> None:
        session_dir = destination.parent
        others = [
            path for extension in FINALIZED_AUDIO_EXTENSIONS
            if (path := session_dir / f"audio{extension}") != destination and path.exists()
        ]
        if not others:
            os.replace(staged, destination)
            return

        backup_dir = Path(tempfile.mkdtemp(prefix=".recording-backup-", dir=session_dir))
        try:
            for other in others:
                other.replace(backup_dir / other.name)
            os.replace(staged, destination)
        except OSError:
            for backup in backup_dir.iterdir():
                try:
                    backup.replace(session_dir / backup.name)
                except OSError:
                    logger.exception(f"Could not restore recording; backup kept at {backup}")
            try:
                backup_dir.rmdir()
            except OSError:
                pass  # A failed restore must leave the backup in place.
            raise
        else:
            shutil.rmtree(backup_dir, ignore_errors=True)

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
                trace_audio_dir.mkdir(exist_ok=True, parents=True)
                audio_file.write_bytes(audio_data)
                metadata_file.write_text(json.dumps(metadata, indent=2), encoding="utf-8")

            logger.info(
                f"Saved audio chunk {chunk_number} for trace {trace_id[:8]}... "
                f"({len(audio_data)} bytes)"
            )

            return audio_file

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
