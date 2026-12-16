"""The session-end upload LiveKit Agents sends to ``LIVEKIT_OBSERVABILITY_URL``.

It is a multipart form with three parts: ``header``, a LiveKit protobuf message
(``MetricsRecordingHeader``) whose ``session_summary`` is the SessionReport as
JSON without its chat history; ``chat_history``, that history as JSON; and
``audio``, the call recording. Together they give Finchvox the same report and
recording that ``finchvox.livekit.on_session_end`` uploads.
"""

import asyncio
import hashlib
import json
import shutil
import tempfile
import time
from collections.abc import Callable
from contextlib import asynccontextmanager, suppress
from pathlib import Path

import aiofiles
import duckdb
from fastapi import UploadFile
from google.protobuf.message import DecodeError
from livekit.protocol.metrics import MetricsRecordingHeader
from loguru import logger
from starlette.concurrency import run_in_threadpool

from finchvox.call_catalog import deployment_storage_id
from finchvox.config import MaintenanceSettings
from finchvox.session_lock import session_write_lock

from .audio_handler import RecordingTooLargeError
from .config import (
    ALLOWED_FINAL_AUDIO_FORMATS,
    MAX_FINAL_AUDIO_FILE_SIZE,
    MAX_JSON_BODY_BYTES,
)
from .livekit_reports import livekit_job_id

PENDING_DIRECTORY = "pending-livekit-recordings"


class RecordingUploadError(ValueError):
    """The upload is not a LiveKit recording upload Finchvox can read."""


class UnsupportedRecordingFormat(ValueError):
    """The recording's file type is not one Finchvox plays."""


class PendingRecordingsFull(Exception):
    """The pending recording directory has reached its configured limit."""


class PendingRecordingConflict(Exception):
    """A different upload for this job has already been acknowledged."""


def _checked_report(report: object) -> dict:
    if not isinstance(report, dict):
        raise RecordingUploadError("SessionReport must be a JSON object")
    if not isinstance(report.get("job_id"), str) or not report["job_id"].strip():
        raise RecordingUploadError("recording carries no LiveKit job ID")
    history = report.get("chat_history")
    items = history.get("items", []) if isinstance(history, dict) else history
    if history is not None and not isinstance(items, list):
        raise RecordingUploadError("chat_history must contain an items list")
    return report


def _redaction_requested(report: dict) -> bool:
    """Whether the session asked LiveKit to redact PII with ``record={"redaction": True}``."""
    options = report.get("options")
    recording = options.get("recording_options") if isinstance(options, dict) else None
    return isinstance(recording, dict) and recording.get("redaction") is True


def _warn_unredacted(job_id: str) -> None:
    # LiveKit leaves the masking of transcripts and audio to the server that stores
    # them, which is LiveKit Cloud's job; Finchvox stores what it receives.
    logger.warning(
        f"LiveKit job {job_id!r} asked for PII redaction, but Finchvox stores the transcript and recording "
        "as received: it does not mask them. To keep that content out of Finchvox, start the session with "
        'record={"transcript": False, "audio": False}. Trace content LiveKit marks as private was already '
        "removed by the agent."
    )


def report_from_upload(header: bytes, chat_history: bytes | None) -> tuple[dict, bool]:
    """Rebuild the SessionReport from the header and the chat history parts.

    Also returns whether the job asked for PII redaction: the header's flag covers
    the LiveKit project setting as well as ``record={"redaction": True}``.
    """
    try:
        message = MetricsRecordingHeader.FromString(header)
    except DecodeError as e:
        raise RecordingUploadError("header is not a LiveKit MetricsRecordingHeader") from e

    report: dict = {}
    if message.session_summary:
        try:
            summary = json.loads(message.session_summary)
        except (ValueError, RecursionError) as e:
            raise RecordingUploadError("session_summary is not valid JSON") from e
        if not isinstance(summary, dict):
            raise RecordingUploadError("session_summary must be a JSON object")
        report.update(summary)
    for key, value in (
        ("job_id", message.job_id),
        ("room_id", message.room_id),
        ("room", message.room_name),
    ):
        if value and not report.get(key):
            report[key] = value
    if message.job_id and report.get("job_id") != message.job_id:
        raise RecordingUploadError("header and session summary disagree on job ID")
    if chat_history:
        try:
            report["chat_history"] = json.loads(chat_history)
        except (ValueError, RecursionError) as e:
            raise RecordingUploadError("chat_history is not valid JSON") from e
    return _checked_report(report), message.redaction_enabled


def pending_recording_key(job_id: str) -> str:
    return hashlib.sha256(job_id.encode()).hexdigest()


async def _read_limited(upload: UploadFile, limit: int, name: str) -> bytes:
    data = await upload.read(limit + 1)
    if len(data) > limit:
        raise RecordingTooLargeError(f"{name} is larger than {limit} bytes")
    return data


class LiveKitRecordingReceiver:
    """Save session-end uploads before LiveKit flushes its last spans."""

    def __init__(
        self, data_dir: Path, *,
        resolve_trace: Callable[[dict, str], str | None],
        publish_upload: Callable[[Path, str, dict, str], None],
        deleted_job: Callable[[str, str], bool],
        maintenance: MaintenanceSettings,
    ):
        self._resolve_trace = resolve_trace
        self._publish = publish_upload
        self._deleted_job = deleted_job
        self.maintenance = maintenance
        self.pending_dir = data_dir / PENDING_DIRECTORY
        self._enqueue_lock = asyncio.Lock()
        self._wake = asyncio.Event()
        self._loop: asyncio.AbstractEventLoop | None = None
        self._worker_failed = False
        self._failed_attachments: set[str] = set()

    @asynccontextmanager
    async def lifespan(self, app):
        """Retry attachment for pending uploads, including after a restart."""
        await run_in_threadpool(self._discard_incomplete_uploads)
        stop = asyncio.Event()
        self._wake = asyncio.Event()
        self._enqueue_lock = asyncio.Lock()
        self._loop = asyncio.get_running_loop()
        self._worker_failed = False
        worker = asyncio.create_task(self._reconcile_loop(stop))
        worker.add_done_callback(self._log_worker_failure)
        try:
            yield
        finally:
            self._loop = None
            stop.set()
            self._wake.set()
            await worker

    def _log_worker_failure(self, worker: asyncio.Task) -> None:
        if not worker.cancelled() and (error := worker.exception()) is not None:
            self._worker_failed = True
            logger.opt(exception=error).error("LiveKit upload matching stopped")

    def audio_attachment_status(self, spans: list[dict], deployment: str) -> str | None:
        job_ids = {job_id for span in spans if (job_id := livekit_job_id(span))}
        if len(job_ids) != 1:
            return None
        key = pending_recording_key(deployment_storage_id(deployment, job_ids.pop()))
        if not any((self.pending_dir / key).glob("audio.*")):
            return None
        if self._worker_failed:
            return "stopped"
        if key in self._failed_attachments:
            return "retrying"
        return "pending"

    def notify_trace_written(self) -> None:
        """Wake attachment from the thread that wrote the trace."""
        if (loop := self._loop) is not None:
            with suppress(RuntimeError):  # The server loop may already be closing.
                loop.call_soon_threadsafe(self._wake.set)

    async def receive(
        self,
        header: UploadFile,
        chat_history: UploadFile | None,
        audio: UploadFile | None,
        deployment: str,
    ) -> None:
        """LiveKit SDK upload: rebuild the report, then queue it like any other."""
        header_bytes = await _read_limited(header, MAX_JSON_BODY_BYTES, "header")
        chat_bytes = (
            await _read_limited(chat_history, MAX_JSON_BODY_BYTES, "chat_history")
            if chat_history is not None
            else None
        )
        report, redaction = report_from_upload(header_bytes, chat_bytes)
        await self.receive_report(report, audio, deployment, redaction_requested=redaction)

    async def receive_json_report(
        self, report: UploadFile, audio: UploadFile | None, deployment: str,
    ) -> None:
        """Python integration upload: the SessionReport as JSON and its recording."""
        try:
            parsed = json.loads(await _read_limited(report, MAX_JSON_BODY_BYTES, "report"))
        except (ValueError, RecursionError) as error:
            raise RecordingUploadError("report is not valid JSON") from error
        await self.receive_report(_checked_report(parsed), audio, deployment)

    async def receive_report(
        self, report: dict, audio: UploadFile | None, deployment: str, *, redaction_requested: bool = False,
    ) -> None:
        """Return once the upload is saved, not when its trace is available."""
        extension = ".ogg"
        if audio is not None:
            extension = Path(audio.filename or "recording.ogg").suffix.lower() or ".ogg"
            if extension not in ALLOWED_FINAL_AUDIO_FORMATS:
                raise UnsupportedRecordingFormat(f"Unsupported recording format: {extension}")
        try:
            report_bytes = json.dumps(
                report, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False,
            ).encode()
        except (ValueError, RecursionError) as error:
            raise RecordingUploadError("SessionReport cannot be saved as UTF-8 JSON") from error
        if await run_in_threadpool(self._deleted_job, report["job_id"], deployment):
            raise RecordingUploadError("Recording belongs to a deleted call")
        key = pending_recording_key(deployment_storage_id(deployment, report["job_id"]))
        async with self._enqueue_lock:
            await run_in_threadpool(self.pending_dir.mkdir, parents=True, exist_ok=True)
            destination = self.pending_dir / key
            staging = Path(
                await run_in_threadpool(
                    tempfile.mkdtemp, prefix=".upload-", dir=self.pending_dir
                )
            )
            try:
                await run_in_threadpool(
                    (staging / "livekit_report.json").write_bytes, report_bytes,
                )
                await run_in_threadpool((staging / "deployment").write_text, deployment, encoding="utf-8")
                if audio is not None:
                    await self._stage_audio(staging / f"audio{extension}", audio)
                await run_in_threadpool(self._publish_pending, staging, destination, report["job_id"], deployment)
            finally:
                await run_in_threadpool(shutil.rmtree, staging, ignore_errors=True)
        if redaction_requested or _redaction_requested(report):
            _warn_unredacted(report["job_id"])
        self._wake.set()

    def _publish_pending(self, staging: Path, destination: Path, job_id: str, deployment: str) -> None:
        with session_write_lock(destination):
            if self._deleted_job(job_id, deployment):
                raise RecordingUploadError("Recording belongs to a deleted call")
            if destination.exists():
                if not self._same_upload(staging, destination):
                    raise PendingRecordingConflict("A different recording upload is already pending for this job")
                return
            if len(self._pending()) >= self.maintenance.pending_upload_limit:
                raise PendingRecordingsFull("Too many LiveKit recordings are awaiting traces")
            staging.rename(destination)

    @staticmethod
    def _same_upload(staging: Path, destination: Path) -> bool:
        files = sorted(path.name for path in staging.iterdir())
        if files != sorted(path.name for path in destination.iterdir()):
            return False
        for name in files:
            with (staging / name).open("rb") as incoming, (destination / name).open("rb") as saved:
                if hashlib.file_digest(incoming, "sha256").digest() != hashlib.file_digest(saved, "sha256").digest():
                    return False
        return True

    def _remove_pending(self, path: Path) -> None:
        with session_write_lock(path), suppress(FileNotFoundError):
            shutil.rmtree(path)

    @staticmethod
    async def _stage_audio(destination: Path, upload: UploadFile) -> None:
        total = 0
        async with aiofiles.open(destination, "wb") as output:
            while chunk := await upload.read(1024 * 1024):
                total += len(chunk)
                if total > MAX_FINAL_AUDIO_FILE_SIZE:
                    raise RecordingTooLargeError("Finalized audio exceeds the upload limit")
                await output.write(chunk)

    def _pending(self) -> list[Path]:
        if not self.pending_dir.exists():
            return []
        return [
            path
            for path in self.pending_dir.iterdir()
            if path.is_dir() and not path.name.startswith(".")
        ]

    def _discard_incomplete_uploads(self) -> None:
        for path in self.pending_dir.glob(".upload-*"):
            try:
                shutil.rmtree(path)
            except OSError:
                logger.exception(f"Could not remove incomplete LiveKit upload {path.name}")

    async def _reconcile_loop(self, stop: asyncio.Event) -> None:
        while not stop.is_set():
            self._wake.clear()
            try:
                for path in await run_in_threadpool(self._pending):
                    if stop.is_set():
                        return
                    try:
                        await self._attach(path)
                    except (OSError, duckdb.IOException):
                        self._failed_attachments.add(path.name)
                        logger.exception(f"Could not attach pending LiveKit recording {path.name}")
            except OSError:
                logger.exception("Could not list pending LiveKit recordings")
            try:
                await asyncio.wait_for(self._wake.wait(), timeout=self.maintenance.pending_upload_check_seconds)
            except TimeoutError:
                pass

    async def _attach(self, path: Path) -> None:
        deployment_file = path / "deployment"
        if not deployment_file.is_file():
            # Every upload records its deployment. A pending folder without one was
            # written before uploads required a credential and can never be
            # attributed to a call.
            if time.time() - path.stat().st_mtime >= self.maintenance.pending_upload_max_age_seconds:
                await run_in_threadpool(self._remove_pending, path)
            return
        deployment = await run_in_threadpool(deployment_file.read_text, encoding="utf-8")
        report_file = path / "livekit_report.json"
        # A missing report means attachment finished before the previous process
        # could remove the spool directory.
        if not report_file.exists():
            await run_in_threadpool(self._remove_pending, path)
            self._failed_attachments.discard(path.name)
            return
        try:
            report = _checked_report(json.loads(await run_in_threadpool(report_file.read_text, encoding="utf-8")))
        except (ValueError, RecursionError):
            logger.exception(f"Discarding invalid pending LiveKit report in {path.name}")
            await run_in_threadpool(self._remove_pending, path)
            self._failed_attachments.discard(path.name)
            return
        if await run_in_threadpool(self._deleted_job, report["job_id"], deployment):
            await run_in_threadpool(self._remove_pending, path)
            self._failed_attachments.discard(path.name)
            return
        trace_id = await run_in_threadpool(self._resolve_trace, report, deployment)
        if not trace_id:
            if time.time() - path.stat().st_mtime >= self.maintenance.pending_upload_max_age_seconds:
                logger.warning(
                    f"Expiring LiveKit recording without a matching trace: {report['job_id']!r}"
                )
                await run_in_threadpool(self._remove_pending, path)
                self._failed_attachments.discard(path.name)
            return
        await run_in_threadpool(self._publish, path, trace_id, report, deployment)
        self._failed_attachments.discard(path.name)
        logger.info(f"Attached LiveKit recording to trace {trace_id[:8]}...")
        await run_in_threadpool(self._remove_pending, path)
