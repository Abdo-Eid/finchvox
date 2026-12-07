"""Match a LiveKit SessionReport to its local trace, and store it there."""

import json
import re
from pathlib import Path

from .audio_handler import publish_livekit_report
from .config import get_session_dir

# LiveKit can export these in a separate trace after the agent session ends.
_SHUTDOWN_SPANS = ("session_end_upload", "on_session_end", "job_shutdown", "room_disconnect")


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
    if exact_job or job_id:
        room_id = room_name = None
    if not any((job_id, room_id, room_name)):
        return None

    sessions_dir = data_dir / "sessions"
    if not sessions_dir.exists():
        return None

    best: tuple[int, float, str] | None = None
    for session_dir in sessions_dir.iterdir():
        if not session_dir.is_dir() or not re.match(r"^[a-f0-9]{32}$", session_dir.name):
            continue
        trace_file = session_dir / f"trace_{session_dir.name}.jsonl"
        if not trace_file.exists():
            continue
        score = 0
        try:
            with trace_file.open(encoding="utf-8") as handle:
                for line in handle:
                    if not line.strip():
                        continue
                    try:
                        span = json.loads(line)
                    except (json.JSONDecodeError, RecursionError):
                        continue
                    if not isinstance(span, dict):
                        continue
                    if exact_job and span.get("name") in _SHUTDOWN_SPANS:
                        continue
                    attrs = _otel_attributes(span)
                    span_job_id = attrs.get("job_id") or attrs.get("lk.job_id")
                    span_room_id = attrs.get("room_id") or attrs.get("lk.room_sid") or attrs.get("lk.room_id")
                    if job_id and str(span_job_id or "") == job_id:
                        score = max(score, 100)
                    if room_id and str(span_room_id or "") == room_id:
                        score = max(score, 70)
                    span_room_name = attrs.get("lk.pii.room_name") or attrs.get("lk.room_name")
                    if room_name and str(span_room_name or "") == room_name:
                        score = max(score, 40)
                    if score >= 100:
                        break
        except (OSError, UnicodeError):
            continue

        if score:
            try:
                modified = trace_file.stat().st_mtime
            except OSError:
                continue
            if job_id and best is not None:
                return None  # More than one trace claims the job.
            candidate = (score, modified, session_dir.name)
            if best is None or candidate > best:
                best = candidate

    return best[2] if best else None


def store_livekit_report(data_dir: Path, trace_id: str, report: dict) -> Path:
    session_dir = get_session_dir(data_dir, trace_id)
    destination = session_dir / "livekit_report.json"
    publish_livekit_report(destination, report)
    return destination
