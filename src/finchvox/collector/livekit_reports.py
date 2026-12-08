"""Match a LiveKit SessionReport to its local trace, and store it there."""

import asyncio
import json
import os
import re
from collections.abc import Iterable, Iterator
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from starlette.concurrency import run_in_threadpool

from .audio_handler import publish_livekit_report
from .config import get_session_dir

# LiveKit can export these in a separate trace after the agent session ends.
_SHUTDOWN_SPANS = ("session_end_upload", "on_session_end", "job_shutdown", "room_disconnect")
_TRACE_ID = re.compile(r"[a-f0-9]{32}")
_BATCH_SECONDS = 0.3
_SCAN_WORKERS = 4


def _otel_attributes(span: dict) -> dict[str, object]:
    """Decode the small subset of OTLP JSON attributes needed for correlation."""
    decoded: dict[str, object] = {}
    attributes = span.get("attributes")
    if not isinstance(attributes, list):
        return decoded
    for attr in attributes:
        if not isinstance(attr, dict):
            continue
        key = attr.get("key")
        value = attr.get("value")
        if not isinstance(key, str) or not isinstance(value, dict):
            continue
        for value_key in (
            "string_value",
            "int_value",
            "double_value",
            "bool_value",
        ):
            if value_key in value:
                decoded[key] = value[value_key]
                break
    return decoded


def livekit_report_identity(report: dict) -> tuple[str | None, str | None, str | None]:
    """Return (job_id, room_id, room_name) across Python/JS report spellings."""
    job_id = report.get("job_id") or report.get("jobId")
    room_id = report.get("room_id") or report.get("roomId")
    room_name = report.get("room") or report.get("room_name") or report.get("roomName")
    return (
        str(job_id) if job_id else None,
        str(room_id) if room_id else None,
        str(room_name) if room_name else None,
    )


def livekit_job_id(record: object) -> str | None:
    if not isinstance(record, dict):
        return None
    attrs = _otel_attributes(record)
    job_id = attrs.get("job_id") or attrs.get("lk.job_id")
    return job_id if isinstance(job_id, str) and job_id else None


def _trace_files(data_dir: Path) -> Iterator[Path]:
    try:
        entries = os.scandir(data_dir / "sessions")
    except FileNotFoundError:
        return
    with entries:
        for entry in entries:
            if _TRACE_ID.fullmatch(entry.name) and entry.is_dir():
                yield Path(entry.path) / f"trace_{entry.name}.jsonl"


def _spans(lines: Iterable[str | bytes]) -> Iterator[dict]:
    for line in lines:
        if not line.strip():
            continue
        try:
            span = json.loads(line)
        except (json.JSONDecodeError, RecursionError):
            continue
        if isinstance(span, dict):
            yield span


def _job_candidates(
    files: Iterator[Path], jobs: set[str], exact_job: bool,
) -> Iterator[tuple[str, set[str]]]:
    for trace_file in files:
        found: set[str] = set()
        try:
            # Skip parsing unrelated spans. Imports can use Unicode escapes
            # in a job attribute name, so those lines still need decoding.
            with trace_file.open("rb") as handle:
                lines = (line for line in handle if b"job_id" in line or b"\\u" in line)
                for span in _spans(lines):
                    if exact_job and span.get("name") in _SHUTDOWN_SPANS:
                        continue
                    attrs = _otel_attributes(span)
                    job = str(attrs.get("job_id") or attrs.get("lk.job_id") or "")
                    if job in jobs:
                        found.add(job)
                        if found == jobs:
                            break
            if found:
                trace_file.stat()
        except (OSError, UnicodeError):
            continue
        if found:
            yield trace_file.parent.name, found


def _resolve_jobs(
    data_dir: Path, jobs: set[str], *, exact_job: bool = False, parallel: bool = False,
) -> dict[str, str]:
    files = _trace_files(data_dir)
    if parallel:
        paths = list(files)
        if len(paths) >= 256:
            # Divide one filesystem scan across a few readers, rather than
            # walking every archive again for each job in the batch.
            partitions = (paths[worker::_SCAN_WORKERS] for worker in range(_SCAN_WORKERS))
            with ThreadPoolExecutor(max_workers=_SCAN_WORKERS) as pool:
                groups = pool.map(lambda part: list(_job_candidates(iter(part), jobs, exact_job)), partitions)
                return _unique_jobs(candidate for group in groups for candidate in group)
        files = iter(paths)
    return _unique_jobs(_job_candidates(files, jobs, exact_job))


def _unique_jobs(candidates: Iterator[tuple[str, set[str]]]) -> dict[str, str]:
    matches: dict[str, str] = {}
    ambiguous: set[str] = set()
    for trace_id, found in candidates:
        for job in found:
            if job in matches:
                # More than one trace claims the job, so neither is safe to use.
                del matches[job]
                ambiguous.add(job)
            elif job not in ambiguous:
                matches[job] = trace_id
    return matches


def resolve_livekit_trace_id(
    data_dir: Path, report: dict, *, exact_job: bool = False
) -> str | None:
    """Find the local OTel trace that belongs to a LiveKit SessionReport.

    LiveKit's report does not currently include the OTel trace ID, but its job,
    room SID, and room name are also emitted on LiveKit spans. Matching these
    values lets a normal ``on_session_end`` callback attach the report/audio
    without application code manually carrying a trace ID through the session.
    Exact job matching ignores shutdown-only traces and declines ambiguous matches.
    """
    job_id, room_id, room_name = livekit_report_identity(report)
    if job_id:
        return _resolve_jobs(data_dir, {job_id}, exact_job=exact_job).get(job_id)
    if exact_job or not (room_id or room_name):
        return None

    best: tuple[int, float, str] | None = None
    for trace_file in _trace_files(data_dir):
        score = 0
        try:
            with trace_file.open(encoding="utf-8") as handle:
                for span in _spans(handle):
                    attrs = _otel_attributes(span)
                    span_room_id = attrs.get("room_id") or attrs.get("lk.room_sid") or attrs.get("lk.room_id")
                    span_room_name = attrs.get("lk.pii.room_name") or attrs.get("lk.room_name")
                    if room_id and str(span_room_id or "") == room_id:
                        score = max(score, 70)
                    if room_name and str(span_room_name or "") == room_name:
                        score = max(score, 40)
            if score:
                candidate = (score, trace_file.stat().st_mtime, trace_file.parent.name)
                if best is None or candidate > best:
                    best = candidate
        except (OSError, UnicodeError):
            continue

    return best[2] if best else None


class LiveKitReportMatcher:
    """Let reports arriving together share one fresh archive scan off the HTTP loop."""

    def __init__(self, data_dir: Path):
        self.data_dir = data_dir
        self._pending: dict[str, list[asyncio.Future[str | None]]] = {}
        self._worker: asyncio.Task[None] | None = None

    async def resolve(self, report: dict) -> str | None:
        job, _, _ = livekit_report_identity(report)
        if not job:
            return await run_in_threadpool(resolve_livekit_trace_id, self.data_dir, report)
        future = asyncio.get_running_loop().create_future()
        self._pending.setdefault(job, []).append(future)
        if self._worker is None:
            self._worker = asyncio.create_task(self._resolve_pending())
        return await future

    async def _resolve_pending(self) -> None:
        try:
            while self._pending:
                await asyncio.sleep(_BATCH_SECONDS)
                batch, self._pending = self._pending, {}
                jobs = {job for job, waiters in batch.items() if any(not waiter.done() for waiter in waiters)}
                try:
                    matches = await run_in_threadpool(
                        _resolve_jobs, self.data_dir, jobs, parallel=True,
                    ) if jobs else {}
                except Exception as error:  # noqa: BLE001 - forward scan failures to all waiting requests
                    for waiters in batch.values():
                        for waiter in waiters:
                            if not waiter.done():
                                waiter.set_exception(error)
                else:
                    for job, waiters in batch.items():
                        for waiter in waiters:
                            if not waiter.done():
                                waiter.set_result(matches.get(job))
        finally:
            self._worker = None


def store_livekit_report(data_dir: Path, trace_id: str, report: dict) -> Path:
    session_dir = get_session_dir(data_dir, trace_id)
    destination = session_dir / "livekit_report.json"
    publish_livekit_report(destination, report)
    return destination
