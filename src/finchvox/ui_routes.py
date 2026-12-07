import json
from functools import wraps
from pathlib import Path
from typing import Annotated

from fastapi import FastAPI, File, HTTPException, UploadFile
from fastapi import Path as PathParameter
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import FileResponse, JSONResponse, Response
from loguru import logger

from finchvox.adapters import get_adapter
from finchvox.audio_utils import (
    combine_chunks_to_temp_file,
    find_chunks,
    find_finalized_audio,
)
from finchvox.collector.audio_handler import recording_start
from finchvox.collector.config import (
    DEFAULT_MAX_UPLOAD_BYTES,
    get_default_data_dir,
    get_session_audio_dir,
    get_session_dir,
    get_sessions_base_dir,
)
from finchvox.collector.livekit_recording import LiveKitRecordingReceiver
from finchvox.conversation import Conversation
from finchvox.livekit_report import (
    load_livekit_report,
    report_events,
    report_messages,
    report_usage,
)
from finchvox.metrics import Metrics
from finchvox.server_info import ServerInfo
from finchvox.session import MALFORMED_SESSION_ERRORS, SAFE_SESSION_ID, Session
from finchvox.session_repository import SessionRepository
from finchvox.static_files import RevalidatedStaticFiles, page_response
from finchvox.temp_file_response import TempFileResponse, TempPathResponse
from finchvox.turn_evidence import TurnEvidence, build_turn_evidence

UI_DIR = Path(__file__).parent / "ui"
if not UI_DIR.exists():
    PROJECT_ROOT = Path(__file__).parent.parent.parent
    UI_DIR = PROJECT_ROOT / "ui"


def _explains_damaged_session(handler):
    """Turn errors from reading damaged session files into an explanation.

    The details go to the server log, not the response, because they can contain
    server paths.
    """

    @wraps(handler)
    async def wrapper(*args, **kwargs):
        try:
            return await handler(*args, **kwargs)
        except MALFORMED_SESSION_ERRORS as e:
            logger.exception("Could not read session data")
            raise HTTPException(
                status_code=500,
                detail=(
                    "Could not read this session; its files may be damaged. "
                    "See the server log for details."
                ),
            ) from e

    return wrapper


_FINALIZED_AUDIO_MEDIA_TYPES = {
    ".opus": "audio/opus",
    ".wav": "audio/wav",
    ".mp3": "audio/mpeg",
    ".ogg": "audio/ogg",
    ".flac": "audio/flac",
    ".webm": "audio/webm",
    ".m4a": "audio/mp4",
}


def _get_finalized_audio_file(data_dir: Path, session_id: str) -> Path | None:
    return find_finalized_audio(get_session_dir(data_dir, session_id))


def _find_session_chunks(data_dir: Path, session_id: str) -> list[tuple[int, Path]]:
    audio_dir = get_session_audio_dir(data_dir, session_id)
    if not audio_dir.exists():
        raise HTTPException(
            status_code=404, detail=f"Audio for session {session_id} not found"
        )

    logger.info(f"Finding audio chunks for session {session_id}")
    chunks = find_chunks(get_sessions_base_dir(data_dir), session_id)

    if not chunks:
        raise HTTPException(
            status_code=404, detail=f"No audio chunks found for session {session_id}"
        )

    logger.info(f"Found {len(chunks)} chunks for session {session_id}")
    return chunks


async def _handle_list_sessions(
    sessions_base_dir: Path, max_upload_bytes: int, page: int
) -> JSONResponse:
    # Reads every session's trace file, so keep it off the event loop.
    result = await run_in_threadpool(SessionRepository(sessions_base_dir).list_paginated, page)
    return JSONResponse({**result.to_dict(), "max_upload_bytes": max_upload_bytes})


def _get_session(data_dir: Path, session_id: str, *, load_metadata: bool = True) -> Session:
    session_dir = get_session_dir(data_dir, session_id)
    if not session_dir.exists():
        raise HTTPException(status_code=404, detail=f"Session {session_id} not found")
    trace_file = session_dir / f"trace_{session_id}.jsonl"
    if not trace_file.exists():
        raise HTTPException(status_code=404, detail=f"Session {session_id} not found")
    return Session(session_dir, load_metadata=load_metadata)


def _get_session_spans(data_dir: Path, session_id: str) -> list[dict]:
    return _get_session(data_dir, session_id, load_metadata=False).get_spans()


def _get_turn_evidence(data_dir: Path, session_id: str, span_id: str) -> TurnEvidence:
    evidence = build_turn_evidence(_get_session_spans(data_dir, session_id), session_id, span_id)
    if evidence is None:
        raise HTTPException(status_code=404, detail="Saved LiveKit agent turn not found")
    return evidence


def _read_session_trace(data_dir: Path, session_id: str) -> JSONResponse:
    spans = _get_session_spans(data_dir, session_id)
    adapter = get_adapter(spans)
    normalized_spans = adapter.normalize_spans(spans)
    last_span_time = None
    for span in normalized_spans:
        if "end_time_unix_nano" in span:
            last_span_time = span["end_time_unix_nano"]
    audio_start = None
    if adapter.get_platform() == "livekit":
        audio_start = recording_start(get_session_dir(data_dir, session_id))
    return JSONResponse(
        {
            "spans": normalized_spans,
            "platform": adapter.get_platform(),
            "last_span_time": last_span_time,
            "audio_start_time_unix_nano": audio_start,
        }
    )


@_explains_damaged_session
async def _handle_get_session_raw(data_dir: Path, session_id: str) -> JSONResponse:
    session = _get_session(data_dir, session_id)
    spans = session.get_spans()
    logs = session.get_logs()

    content = {"traces": spans, "logs": logs}

    report_file = session.session_dir / "livekit_report.json"
    if report_file.exists():
        content["livekit_session_report"] = json.loads(report_file.read_text(encoding="utf-8"))

    if session.has_environment:
        content["environment"] = json.loads(session.environment_file.read_text())

    return JSONResponse(
        content=content,
        media_type="application/json",
        headers={"Content-Type": "application/json; charset=utf-8"},
    )


@_explains_damaged_session
async def _handle_get_session_logs(
    data_dir: Path, session_id: str, limit: int
) -> JSONResponse:
    session = _get_session(data_dir, session_id)
    logs = session.get_logs()

    logs.sort(key=lambda log: int(log.get("time_unix_nano", 0)))
    total_count = len(logs)

    return JSONResponse(
        {
            "logs": logs[:limit],
            "total_count": total_count,
            "limit": limit,
            "trace_start_time": session.start_time_nano,
        }
    )


def _read_session_conversation(
    data_dir: Path, session_id: str
) -> JSONResponse:
    session = _get_session(data_dir, session_id, load_metadata=False)
    spans = session.get_spans()
    adapter = get_adapter(spans)
    normalized_spans = adapter.normalize_spans(spans)
    trace_messages = Conversation(normalized_spans).to_dict_list()

    report = load_livekit_report(session.session_dir)
    if report:
        enriched_messages = report_messages(report, trace_messages)
        if enriched_messages:
            return JSONResponse(
                {
                    "messages": enriched_messages,
                    "events": report_events(report),
                    "source": "livekit_session_report",
                }
            )

    return JSONResponse(
        {"messages": trace_messages, "events": [], "source": "opentelemetry"}
    )


@_explains_damaged_session
async def _handle_get_session_audio(
    data_dir: Path,
    session_id: str,
    as_download: bool = False,
) -> FileResponse:
    disposition = "attachment" if as_download else "inline"

    def headers(extension: str) -> dict[str, str]:
        return {
            "Content-Disposition": f"{disposition}; filename=session_{session_id}{extension}"
        }

    finalized = _get_finalized_audio_file(data_dir, session_id)
    if finalized:
        media_type = _FINALIZED_AUDIO_MEDIA_TYPES.get(
            finalized.suffix, "application/octet-stream"
        )
        return FileResponse(
            str(finalized), media_type=media_type, headers=headers(finalized.suffix)
        )

    chunks = _find_session_chunks(data_dir, session_id)
    merged_audio = await run_in_threadpool(combine_chunks_to_temp_file, chunks)
    return TempPathResponse(
        str(merged_audio), media_type="audio/wav", headers=headers(".wav")
    )


def _handle_get_session_audio_status(
    data_dir: Path, session_id: str, recordings: LiveKitRecordingReceiver | None
) -> JSONResponse:
    finalized = _get_finalized_audio_file(data_dir, session_id)
    if finalized:
        return JSONResponse(
            {
                "finalized": True,
                "format": finalized.suffix[1:],
                "size_bytes": finalized.stat().st_size,
                "last_modified": finalized.stat().st_mtime,
            }
        )

    audio_dir = get_session_audio_dir(data_dir, session_id)

    if not audio_dir.exists():
        result = {"finalized": False, "chunk_count": 0, "last_modified": None}
        if recordings is not None:
            session = Session(get_session_dir(data_dir, session_id), load_metadata=False)
            state = recordings.audio_attachment_status(session.get_spans())
            if state is not None:
                result["attachment_status"] = state
        return JSONResponse(result)

    chunks = find_chunks(get_sessions_base_dir(data_dir), session_id)

    last_modified = None
    if chunks:
        last_modified = max(chunk_path.stat().st_mtime for _, chunk_path in chunks)

    return JSONResponse(
        {
            "finalized": False,
            "chunk_count": len(chunks),
            "last_modified": last_modified,
        }
    )


async def _handle_upload_session(
    sessions_base_dir: Path, file: UploadFile, max_upload_bytes: int
) -> JSONResponse:
    session, error_msg = await run_in_threadpool(
        Session.from_zip, file.file, sessions_base_dir, max_upload_bytes
    )
    if error_msg:
        raise HTTPException(status_code=400, detail=error_msg)

    return JSONResponse({"success": True, "session_id": session.session_id})


@_explains_damaged_session
async def _handle_get_session_exceptions(
    data_dir: Path, session_id: str
) -> JSONResponse:
    session = _get_session(data_dir, session_id)
    return JSONResponse({"exceptions": session.get_exceptions()})


def _read_session_metrics(data_dir: Path, session_id: str) -> JSONResponse:
    session = _get_session(data_dir, session_id, load_metadata=False)
    spans = session.get_spans()
    adapter = get_adapter(spans)
    normalized_spans = adapter.normalize_spans(spans)
    trace_messages = Conversation(normalized_spans).to_dict_list()
    report = load_livekit_report(session.session_dir)
    report_message_list = report_messages(report, trace_messages) if report else []
    usage = report_usage(report) if report else []
    metrics = Metrics(normalized_spans, report_messages=report_message_list, usage=usage)
    return JSONResponse(metrics.to_dict())


async def _handle_download_session(
    data_dir: Path, session_id: str
) -> TempFileResponse:
    session = _get_session(data_dir, session_id)
    zip_file = await run_in_threadpool(session.to_zip)
    return TempFileResponse(
        zip_file,
        media_type="application/zip",
        headers={
            "Content-Disposition": f"attachment; filename=finchvox_session_{session_id}.zip",
        },
    )


@_explains_damaged_session
async def _handle_get_session_environment(
    data_dir: Path, session_id: str
) -> JSONResponse:
    session_dir = get_session_dir(data_dir, session_id)
    env_file = session_dir / f"environment_{session_id}.json"

    if not env_file.exists():
        raise HTTPException(status_code=404, detail="Environment data not found")

    return JSONResponse(json.loads(env_file.read_text()))


def register_ui_routes(
    app: FastAPI,
    data_dir: Path | None = None,
    max_upload_bytes: int = DEFAULT_MAX_UPLOAD_BYTES,
    server_info: ServerInfo | None = None,
    *,
    recordings: LiveKitRecordingReceiver | None = None,
):
    if data_dir is None:
        data_dir = get_default_data_dir()
    if server_info is None:
        server_info = ServerInfo.describe(data_dir=data_dir, max_upload_bytes=max_upload_bytes)

    sessions_base_dir = get_sessions_base_dir(data_dir)

    for folder in ("css", "js", "lib", "images"):
        app.mount(f"/{folder}", RevalidatedStaticFiles(directory=str(UI_DIR / folder)), name=folder)

    @app.get("/favicon.ico")
    async def favicon():
        return page_response(UI_DIR / "images" / "favicon.ico")

    @app.get("/")
    async def index():
        return page_response(UI_DIR / "sessions_list.html")

    @app.get("/sessions/{session_id}")
    async def session_detail_page(session_id: str):
        return page_response(UI_DIR / "session_detail.html")

    @app.get("/settings")
    async def settings_page():
        return page_response(UI_DIR / "settings.html")

    # Read-only on purpose; see finchvox.server_info.
    @app.get("/api/settings/server")
    async def get_server_settings() -> JSONResponse:
        return JSONResponse(server_info.to_dict())

    @app.get("/api/sessions")
    async def list_sessions(page: int = 1) -> JSONResponse:
        """List saved sessions, newest trace start first.

        Each entry in `sessions` has a `session_id` and `service_name`.
        `start_time` and `end_time` are Unix seconds; `duration_ms` is the
        full trace duration, not a reply time. Time fields may be null.
        For LiveKit, `trace.turn_count` counts caller and agent turns, not replies.
        Pages are numbered from 1. `has_next_page` indicates more results.
        """
        return await _handle_list_sessions(sessions_base_dir, max_upload_bytes, page)

    @app.delete("/api/sessions/{session_id}", status_code=204, response_class=Response)
    def delete_session(session_id: str) -> None:
        try:
            SessionRepository(sessions_base_dir).delete(session_id)
        except ValueError as e:
            raise HTTPException(status_code=400, detail=str(e)) from e
        except FileNotFoundError as e:
            raise HTTPException(status_code=404, detail="Session not found") from e
        except PermissionError as e:
            logger.warning(f"Session {session_id} could not be deleted: {e}")
            raise HTTPException(
                status_code=409,
                detail="Could not delete this session. Close any playback or download and try again.",
            ) from e
        except OSError as e:
            logger.exception(f"Could not delete session {session_id}")
            raise HTTPException(
                status_code=500, detail="Could not delete this session. See the server log."
            ) from e

    @app.get("/api/sessions/{session_id}/trace")
    @_explains_damaged_session
    async def get_session_trace(session_id: str) -> JSONResponse:
        """Read the timed steps (spans) recorded for a session.

        Each entry in `spans` has a `name` and is identified by `span_id_hex`.
        `parent_span_id_hex`, when present, points to the containing span.
        `start_time_unix_nano` and `end_time_unix_nano` are Unix nanoseconds;
        they can be strings (as stored by the collector) or integers (in imports).
        `_normalized` contains display categories and available timings in
        seconds. The response includes spans hidden by default in the UI.
        A saved span can be opened at `/sessions/{session_id}#trace?span={span_id_hex}`.
        """
        return await run_in_threadpool(_read_session_trace, data_dir, session_id)

    @app.get("/api/sessions/{session_id}/raw")
    async def get_session_raw(session_id: str) -> JSONResponse:
        return await _handle_get_session_raw(data_dir, session_id)

    @app.get("/api/sessions/{session_id}/logs")
    async def get_session_logs(session_id: str, limit: int = 1000) -> JSONResponse:
        return await _handle_get_session_logs(data_dir, session_id, limit)

    @app.get("/api/sessions/{session_id}/conversation")
    @_explains_damaged_session
    async def get_session_conversation(session_id: str) -> JSONResponse:
        return await run_in_threadpool(_read_session_conversation, data_dir, session_id)

    @app.get("/api/sessions/{session_id}/exceptions")
    async def get_session_exceptions(session_id: str) -> JSONResponse:
        return await _handle_get_session_exceptions(data_dir, session_id)

    @app.get("/api/sessions/{session_id}/audio")
    async def get_session_audio(session_id: str):
        return await _handle_get_session_audio(data_dir, session_id)

    @app.get("/api/sessions/{session_id}/audio/status")
    @_explains_damaged_session
    async def get_session_audio_status(session_id: str) -> JSONResponse:
        return await run_in_threadpool(
            _handle_get_session_audio_status, data_dir, session_id, recordings
        )

    @app.get("/api/sessions/{session_id}/metrics")
    @_explains_damaged_session
    async def get_session_metrics(session_id: str) -> JSONResponse:
        """Read per-session timings derived from spans and the session report.

        `user_bot_latency.data_points[].latency_ms` is the reported end-to-end
        reply timing. This is not measured from the recording. `series` holds
        available speech recognition (`stt`), language model (`llm`), and
        speech synthesis (`tts`) points in `ttfb_ms`: transcription delay
        for LiveKit STT, time to first model output for LLM, and time to first
        synthesized audio for TTS. `turn_breakdown` holds available stage
        delays in `latency_ms`. Stages can overlap; do not add them together.

        `relative_time_ms` is relative to the first span, not the recording.
        A point's `span_id` refers to a saved span when non-empty. For reply
        latency this normally identifies the turn, not an individual request.
        For evidence attached to a saved LiveKit agent turn, see
        `GET /api/sessions/{session_id}/turns/{span_id}`.
        A null `user_bot_latency` or absent series means no usable value,
        not zero. `stats.count` counts measurements, not all turns; some
        report values are used only when the corresponding span series is empty.
        """
        return await run_in_threadpool(_read_session_metrics, data_dir, session_id)

    @app.get(
        "/api/sessions/{session_id}/turns/{span_id}",
        responses={404: {"description": "No saved LiveKit agent turn with this ID"}},
    )
    @_explains_damaged_session
    async def get_session_turn_evidence(
        session_id: Annotated[str, PathParameter(pattern=rf"^{SAFE_SESSION_ID.pattern}$")],
        span_id: str,
    ) -> TurnEvidence:
        """Read timing evidence and browser links for one saved LiveKit agent turn.

        `timings_ms` contains values recorded on the turn span, not measured from
        audio or inferred from the session report. `steps` contains model, speech
        synthesis/playback, and tool spans nested under this turn in the trace; it
        skips hidden wrappers and does not guess based on overlapping timestamps.
        It returns up to 50 steps in start-time order; `step_count` is the number
        before that limit. Use the full trace if more steps are needed.
        `first_output_ms` is the wait for first model output or synthesized audio.
        `null` means unavailable or not applicable, not zero. A saved agent turn
        still returns evidence when its reply timing is missing. Timings overlap
        and should not be added. `relative_time_ms` is relative to the first trace span.
        Links in `trace_url` are relative to this server. No transcripts, prompts,
        audio, tool arguments, or tool results are returned.
        """
        return await run_in_threadpool(_get_turn_evidence, data_dir, session_id, span_id)

    @app.get("/api/sessions/{session_id}/download")
    async def download_session(session_id: str):
        return await _handle_download_session(data_dir, session_id)

    @app.post("/api/sessions/upload", max_body_size=max_upload_bytes)
    async def upload_session(file: Annotated[UploadFile, File()]):
        return await _handle_upload_session(sessions_base_dir, file, max_upload_bytes)

    @app.get("/api/sessions/{session_id}/environment")
    async def get_session_environment(session_id: str):
        return await _handle_get_session_environment(data_dir, session_id)
