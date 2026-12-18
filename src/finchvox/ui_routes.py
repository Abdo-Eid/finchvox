from collections.abc import Awaitable, Callable
from functools import wraps
from pathlib import Path
from typing import Annotated

from fastapi import FastAPI, File, HTTPException, Query, Request, UploadFile
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import JSONResponse, Response
from loguru import logger
from obstore.exceptions import BaseError

from finchvox.adapters import get_adapter
from finchvox.audio_utils import combine_chunks_to_temp_file
from finchvox.call_summary import CallSummary, read_call_summary
from finchvox.collector.config import (
    DEFAULT_MAX_UPLOAD_BYTES,
    get_default_data_dir,
)
from finchvox.collector.livekit_recording import LiveKitRecordingReceiver
from finchvox.conversation_replay import (
    Transcript,
    conversation_messages,
    read_conversation,
    transcript_lines,
)
from finchvox.exchanges import ExchangesAnswer, read_exchanges
from finchvox.livekit_report import report_usage
from finchvox.metrics import Metrics
from finchvox.recording_response import FINALIZED_AUDIO_MEDIA_TYPES, recording_response
from finchvox.server_info import ServerInfo
from finchvox.session import MALFORMED_SESSION_ERRORS, Session
from finchvox.session_repository import ReplayRepository
from finchvox.shared_accounts import CONTENT_KEY
from finchvox.static_files import RevalidatedStaticFiles, page_response
from finchvox.temp_file_response import TempFileResponse, TempPathResponse
from finchvox.trace_fields import (
    session_labels,
    span_labels,
    span_timing,
    trace_bounds,
    unique_spans,
)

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


def _find_session_chunks(repository: ReplayRepository, session_id: str) -> list[tuple[int, Path]]:
    chunks = repository.audio_chunks(session_id)
    if chunks is None:
        raise HTTPException(
            status_code=404, detail=f"Audio for session {session_id} not found"
        )

    logger.info(f"Finding audio chunks for session {session_id}")
    if not chunks:
        raise HTTPException(
            status_code=404, detail=f"No audio chunks found for session {session_id}"
        )

    logger.info(f"Found {len(chunks)} chunks for session {session_id}")
    return chunks


async def _handle_list_sessions(
    repository: ReplayRepository, max_upload_bytes: int, page: int,
) -> JSONResponse:
    result = await run_in_threadpool(repository.list_paginated, page)
    payload = result.to_dict()
    # Every signed-in user reads this list; the server path is for operators
    # (GET /api/settings/server).
    del payload["data_dir"]
    return JSONResponse({**payload, "max_upload_bytes": max_upload_bytes})


def _get_session(repository: ReplayRepository, session_id: str, *, load_metadata: bool = True) -> Session:
    session = repository.open(session_id, load_metadata=load_metadata)
    if session is None:
        raise HTTPException(status_code=404, detail=f"Session {session_id} not found")
    return session


def _read_session_trace(repository: ReplayRepository, session_id: str) -> JSONResponse:
    session = _get_session(repository, session_id, load_metadata=False)
    spans = unique_spans(session.replay_spans())
    adapter = get_adapter(spans)
    normalized_spans = adapter.normalize_spans(spans)
    origin, end = trace_bounds(normalized_spans)
    for span in normalized_spans:
        span.update(span_labels(span))
        timing = span_timing(span, origin)
        for key in ("start_time_unix_nano", "end_time_unix_nano"):
            if timing[key] is not None:
                timing[key] = str(timing[key])
        span["timing"] = timing
    audio_start = repository.trace_recording_start(session) if adapter.get_platform() == "livekit" else None
    return JSONResponse(
        {
            "spans": normalized_spans,
            "platform": adapter.get_platform(),
            "service_name": session_labels(normalized_spans)["service_name"],
            "last_span_time": str(end) if end is not None else None,
            "audio_start_time_unix_nano": audio_start,
        }
    )


@_explains_damaged_session
async def _handle_get_session_raw(repository: ReplayRepository, session_id: str) -> JSONResponse:
    session = _get_session(repository, session_id)
    spans = session.get_spans()
    logs = session.get_logs()

    content = {"traces": spans, "logs": logs}

    if session.has_report:
        content["livekit_session_report"] = session.read_raw_report()

    if session.has_environment:
        content["environment"] = session.read_environment()

    return JSONResponse(
        content=content,
        media_type="application/json",
        headers={"Content-Type": "application/json; charset=utf-8"},
    )


@_explains_damaged_session
async def _handle_get_session_logs(
    repository: ReplayRepository, session_id: str, limit: int
) -> JSONResponse:
    session = _get_session(repository, session_id)
    logs = session.replay_logs()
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
    repository: ReplayRepository, session_id: str
) -> JSONResponse:
    session = _get_session(repository, session_id, load_metadata=False)
    return JSONResponse(read_conversation(session, repository))


def _read_session_transcript(
    repository: ReplayRepository, session_id: str, from_seconds: float | None, to_seconds: float | None,
) -> JSONResponse:
    session = _get_session(repository, session_id, load_metadata=False)
    return JSONResponse({"lines": transcript_lines(
        session, repository, from_seconds=from_seconds, to_seconds=to_seconds,
    )})


def _read_session_exchanges(
    repository: ReplayRepository, session_id: str, from_seconds: float | None, to_seconds: float | None,
    exchange_id: str | None,
) -> JSONResponse:
    session = _get_session(repository, session_id, load_metadata=False)
    result = read_exchanges(
        session, repository, from_seconds=from_seconds, to_seconds=to_seconds, exchange_id=exchange_id,
    )
    if exchange_id is not None and not result["exchanges"]:
        raise HTTPException(404, "Exchange not found in the saved session")
    return JSONResponse(result)


@_explains_damaged_session
async def _handle_get_session_audio(
    request: Request,
    repository: ReplayRepository,
    session_id: str,
    as_download: bool = False,
):
    disposition = "attachment" if as_download else "inline"

    def headers(extension: str) -> dict[str, str]:
        return {
            "Content-Disposition": f"{disposition}; filename=session_{session_id}{extension}"
        }

    finalized = repository.finalized_recording(session_id)
    if finalized is not None:
        media_type = FINALIZED_AUDIO_MEDIA_TYPES.get(
            finalized.suffix, "application/octet-stream"
        )
        return await recording_response(
            request,
            finalized,
            media_type=media_type,
            disposition=disposition,
            filename=f"session_{session_id}{finalized.suffix}",
        )

    chunks = _find_session_chunks(repository, session_id)
    merged_audio = await run_in_threadpool(combine_chunks_to_temp_file, chunks)
    return TempPathResponse(
        str(merged_audio), media_type="audio/wav", headers=headers(".wav")
    )


def _handle_get_session_audio_status(
    repository: ReplayRepository, session_id: str, recordings: LiveKitRecordingReceiver | None
) -> JSONResponse:
    finalized = repository.finalized_recording(session_id)
    if finalized is not None:
        try:
            stat = finalized.stat()
        except FileNotFoundError:
            stat = None
        except (BaseError, OSError) as error:
            logger.exception("Could not read recording metadata")
            raise HTTPException(
                status_code=503, detail="Recording storage is unavailable"
            ) from error
        if stat is not None:
            return JSONResponse(
                {
                    "finalized": True,
                    "format": finalized.suffix[1:],
                    "size_bytes": stat.size,
                    "last_modified": stat.last_modified,
                }
            )

    chunks = repository.audio_chunks(session_id)
    if chunks is None:
        result = {"finalized": False, "chunk_count": 0, "last_modified": None}
        if recordings is not None:
            state = recordings.audio_attachment_status(*repository.recording_match_evidence(session_id))
            if state is not None:
                result["attachment_status"] = state
        return JSONResponse(result)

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
    repository: ReplayRepository, file: UploadFile, max_upload_bytes: int,
) -> JSONResponse:
    session, error_msg = await run_in_threadpool(
        repository.import_zip, file.file, max_upload_bytes
    )
    if error_msg:
        raise HTTPException(status_code=400, detail=error_msg)

    return JSONResponse({"success": True, "session_id": session.session_id})


@_explains_damaged_session
async def _handle_get_session_exceptions(
    repository: ReplayRepository, session_id: str
) -> JSONResponse:
    session = _get_session(repository, session_id)
    return JSONResponse({"exceptions": session.get_exceptions()})


def _read_session_metrics(repository: ReplayRepository, session_id: str) -> JSONResponse:
    session = _get_session(repository, session_id, load_metadata=False)
    spans = unique_spans(session.get_spans())
    adapter = get_adapter(spans)
    normalized_spans = adapter.normalize_spans(spans)
    report = session.livekit_report()
    _, report_message_list = conversation_messages(normalized_spans, report)
    usage = report_usage(report) if report else []
    metrics = Metrics(normalized_spans, report_messages=report_message_list, usage=usage)
    return JSONResponse(metrics.to_dict())


async def _handle_download_session(
    repository: ReplayRepository, session_id: str
) -> TempFileResponse:
    session = _get_session(repository, session_id)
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
    repository: ReplayRepository, session_id: str
) -> JSONResponse:
    try:
        return JSONResponse(repository.read_environment(session_id))
    except FileNotFoundError as error:
        raise HTTPException(status_code=404, detail="Environment data not found") from error


def register_ui_routes(
    app: FastAPI,
    data_dir: Path | None = None,
    max_upload_bytes: int = DEFAULT_MAX_UPLOAD_BYTES,
    server_info: ServerInfo | None = None,
    *,
    recordings: LiveKitRecordingReceiver | None = None,
    repository: ReplayRepository,
    delete_session: Callable[[str], Awaitable[bool]] | None = None,
):
    if data_dir is None:
        data_dir = get_default_data_dir()
    if server_info is None:
        server_info = ServerInfo.describe(data_dir=data_dir, max_upload_bytes=max_upload_bytes)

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

    @app.get("/api/access")
    async def access(request: Request):
        identity = getattr(request.state, "identity", None)
        return {"operator": bool(identity and identity.operator)}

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
        Pages are numbered from 1. `has_next_page` indicates more results.
        """
        return await _handle_list_sessions(repository, max_upload_bytes, page)

    @app.delete(
        "/api/sessions/{session_id}", status_code=204, response_class=Response,
        responses={202: {"description": "Session hidden; recording cleanup is pending"}},
    )
    async def delete_session_route(session_id: str) -> Response:
        try:
            if delete_session is None:
                complete = await run_in_threadpool(repository.delete, session_id)
            else:
                complete = await delete_session(session_id)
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
        if not complete:
            return JSONResponse({"status": "cleanup_pending"}, status_code=202)
        return Response(status_code=204)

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
        return await run_in_threadpool(_read_session_trace, repository, session_id)

    @app.get("/api/sessions/{session_id}/raw")
    async def get_session_raw(session_id: str) -> JSONResponse:
        return await _handle_get_session_raw(repository, session_id)

    @app.get("/api/sessions/{session_id}/logs")
    async def get_session_logs(session_id: str, limit: int = 1000) -> JSONResponse:
        return await _handle_get_session_logs(repository, session_id, limit)

    @app.get("/api/sessions/{session_id}/conversation", tags=["Replay page (unstable)"])
    @_explains_damaged_session
    async def get_session_conversation(session_id: str) -> JSONResponse:
        """The replay page's transcript, with its internal fields. Not a stable contract.

        Integrations read `GET /api/v1/sessions/{session_id}/transcript` instead.
        """
        return await run_in_threadpool(_read_session_conversation, repository, session_id)

    # `responses` only documents each answer: a response_model would filter it.
    @app.get("/api/v1/sessions/{session_id}/transcript", tags=["Call content"],
             responses={200: {"model": Transcript}})
    @_explains_damaged_session
    async def get_session_transcript(
        session_id: str,
        from_seconds: Annotated[float | None, Query(ge=0, allow_inf_nan=False)] = None,
        to_seconds: Annotated[float | None, Query(ge=0, allow_inf_nan=False)] = None,
    ) -> JSONResponse:
        """Read what the caller and the voice agent said, one line per turn.

        Drafts dropped before they played are left out. `turn_status` is
        `partly_played` for a reply cut off after it started and `not_in_history`
        for a caller turn LiveKit committed but left out of its history.
        `start_seconds` counts from the call's first trace step and is
        `approximate` when it comes from the message time rather than recorded
        speech; `from_seconds` and `to_seconds` select by it, end exclusive.

        `audio_start_seconds` and `audio_end_seconds` count from the recording's
        start. For standard stereo LiveKit Ogg Opus, `audio_channel` is 0 for the
        caller or 1 for the agent. `ffmpeg_command` cuts the turn with 250 ms of
        padding after replacing `<recording>` with a local path. A `missing`
        object explains each null field. `trace_url` is relative and opens with
        a browser sign-in.
        """
        if from_seconds is not None and to_seconds is not None and from_seconds >= to_seconds:
            raise HTTPException(422, "'from_seconds' must be earlier than 'to_seconds'")
        return await run_in_threadpool(_read_session_transcript, repository, session_id, from_seconds, to_seconds)

    @app.get("/api/v1/sessions/{session_id}/exchanges", tags=["Call content"],
             responses={200: {"model": ExchangesAnswer}})
    @_explains_damaged_session
    async def get_session_exchanges(
        session_id: str,
        from_seconds: Annotated[float | None, Query(ge=0, allow_inf_nan=False)] = None,
        to_seconds: Annotated[float | None, Query(ge=0, allow_inf_nan=False)] = None,
        exchange_id: Annotated[str | None, Query(min_length=1, max_length=256)] = None,
    ) -> JSONResponse:
        """Read LiveKit exchanges with transcripts, drafts, speech requests, tools and logs.

        Select one saved exchange ID, or use `from_seconds` and `to_seconds`
        (from the start of the trace, not the recording) to select overlapping
        exchanges; `to_seconds` is exclusive. Guessed associations are marked in
        the response. `flags` are short sentences for people to read; every flag
        is derived from fields in the same exchange, so read those instead.
        """
        if exchange_id is not None and (from_seconds is not None or to_seconds is not None):
            raise HTTPException(422, "Select an exchange ID or a time range, not both")
        if from_seconds is not None and to_seconds is not None and from_seconds >= to_seconds:
            raise HTTPException(422, "'from_seconds' must be earlier than 'to_seconds'")
        return await run_in_threadpool(
            _read_session_exchanges, repository, session_id, from_seconds, to_seconds, exchange_id,
        )

    @app.get("/api/sessions/{session_id}/exceptions")
    async def get_session_exceptions(session_id: str) -> JSONResponse:
        return await _handle_get_session_exceptions(repository, session_id)

    @app.get("/api/v1/sessions/{session_id}/audio", tags=["Call content"], response_class=Response, responses={
        200: {"description": "The recording as saved, usually LiveKit's stereo Ogg Opus.",
              "content": {media_type: {} for media_type in sorted(set(FINALIZED_AUDIO_MEDIA_TYPES.values()))}},
    })
    async def get_session_audio(request: Request, session_id: str):
        """Download the call's recording as saved. Supports byte ranges."""
        return await _handle_get_session_audio(request, repository, session_id)

    @app.head("/api/v1/sessions/{session_id}/audio", include_in_schema=False)
    async def head_session_audio(request: Request, session_id: str):
        return await _handle_get_session_audio(request, repository, session_id)

    @app.get("/api/sessions/{session_id}/audio/status")
    @_explains_damaged_session
    async def get_session_audio_status(session_id: str) -> JSONResponse:
        return await run_in_threadpool(
            _handle_get_session_audio_status, repository, session_id, recordings
        )

    @app.get("/api/sessions/{session_id}/metrics")
    @_explains_damaged_session
    async def get_session_metrics(session_id: str) -> JSONResponse:
        """Read per-session timings derived from spans and the session report.

        `user_bot_latency.data_points[].latency_ms` is the reported end-to-end
        reply timing. This is not measured from the recording. For LiveKit,
        `user_bot_latency.reply_count` is the number of agent replies the caller
        heard in full after first speaking, and `timed_reply_count` how many
        of those LiveKit timed; it leaves out replies restarted by more caller
        speech. `stats.count` counts every LiveKit timing, including a reply
        that was cut off: the analysis API's turns with a `reply_latency_ms`.
        `estimated_data_points` estimate the untimed replies from the report's
        speech times (caller stop to agent start); they are not in `stats`.
        `turn_counts` splits caller and agent turns by what the caller heard:
        `spoken`, `partly_played`, `abandoned`, `without_speech`.
        `series` holds
        available speech recognition (`stt`), language model (`llm`), and
        speech synthesis (`tts`) points in `ttfb_ms`: transcription delay
        for LiveKit STT, time to first model output for LLM, and time to first
        synthesized audio for TTS. `turn_breakdown` holds available stage
        delays in `latency_ms`. Stages can overlap; do not add them together.

        `relative_time_ms` is relative to the first span, not the recording.
        A point's `span_id` refers to a saved span when non-empty. For reply
        latency this normally identifies the turn, not an individual request.
        For evidence attached to a saved LiveKit agent turn, see
        `GET /api/v1/sessions/{session_id}/spans/{span_id}`.
        A null `user_bot_latency` or absent series means no usable value,
        not zero. `stats.count` includes measurements without a chart timestamp; some
        report values are used only when the corresponding span series is empty.
        """
        return await run_in_threadpool(_read_session_metrics, repository, session_id)

    @app.get("/api/v1/sessions/{session_id}/summary", tags=["Local analysis"],
             responses={200: {"model": CallSummary}})
    @_explains_damaged_session
    async def get_call_summary(request: Request, session_id: str) -> JSONResponse:
        """Read setup, recording availability, and reply timing for a saved LiveKit call."""
        # A content key or a browser sign-in can read call content; a timing key can't.
        include_instructions = getattr(request.state, "credential_purpose", None) in {CONTENT_KEY, "browser"}
        session = await run_in_threadpool(_get_session, repository, session_id, load_metadata=False)
        summary = await run_in_threadpool(read_call_summary, session, include_instructions=include_instructions)
        if summary is None:
            raise HTTPException(404, "LiveKit session not found")
        request.state.audit_content_read = include_instructions and bool(summary.get("instructions"))
        return JSONResponse(summary)

    @app.get("/api/sessions/{session_id}/download")
    async def download_session(session_id: str):
        return await _handle_download_session(repository, session_id)

    @app.post("/api/sessions/upload", max_body_size=max_upload_bytes)
    async def upload_session(file: Annotated[UploadFile, File()]):
        return await _handle_upload_session(repository, file, max_upload_bytes)

    @app.get("/api/sessions/{session_id}/environment")
    async def get_session_environment(session_id: str):
        return await _handle_get_session_environment(repository, session_id)
