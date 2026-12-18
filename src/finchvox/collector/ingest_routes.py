"""Every way call evidence reaches Finchvox, under ``/ingest``.

The access middleware has already verified an upload credential before any of
these handlers run or a body is read. The deployment always comes from that
credential, never from the request, so two deployments that send the same trace
or job ID stay separate.

- ``/ingest/otlp/v1/{traces,logs,metrics}``: standard OTLP/HTTP. Any framework
  that exports OpenTelemetry reaches Finchvox here without Finchvox code.
- ``/ingest/v1/calls/{trace_id}/...``: what OTLP does not carry: environment
  data and the call recording, whole or in numbered parts.
- ``/ingest/livekit/...``: LiveKit-specific translation. The SDK's own
  ``LIVEKIT_OBSERVABILITY_URL`` uploads (the middleware moves the credential out
  of the path) and the Python integration's SessionReport upload.
"""

import json
import re
from collections.abc import Callable
from pathlib import Path
from typing import Annotated

import duckdb
from fastapi import FastAPI, File, Form, HTTPException, Request, UploadFile, status
from fastapi.responses import JSONResponse, Response
from loguru import logger
from starlette.concurrency import run_in_threadpool

from finchvox.call_catalog import deployment_storage_id

from .audio_handler import (
    AudioHandler,
    DeletedRecordingError,
    RecordingTooLargeError,
    stage_final_recording,
)
from .config import (
    ALLOWED_AUDIO_FORMATS,
    ALLOWED_FINAL_AUDIO_FORMATS,
    MAX_AUDIO_FILE_SIZE,
    MAX_FINAL_AUDIO_FILE_SIZE,
    MAX_JSON_BODY_BYTES,
    MAX_OTLP_BYTES,
    UPLOAD_BODY_MARGIN_BYTES,
)
from .livekit_recording import (
    LiveKitRecordingReceiver,
    PendingRecordingConflict,
    PendingRecordingsFull,
    RecordingUploadError,
    UnsupportedRecordingFormat,
)
from .otlp_http import (
    PROTOBUF_MEDIA_TYPE,
    OtlpBodyError,
    OtlpBodyTooLarge,
    OtlpHttpReceiver,
    UnsupportedEncoding,
)
from .otlp_records import ExportUnavailable

_TRACE_ID = re.compile(r"[a-f0-9]{32}")
_SIGNALS = ("traces", "logs", "metrics")
_INVALID_JSON_ERRORS = (ValueError, RecursionError)

_OTLP_ERRORS = {
    UnsupportedEncoding: status.HTTP_415_UNSUPPORTED_MEDIA_TYPE,
    OtlpBodyTooLarge: status.HTTP_413_CONTENT_TOO_LARGE,
    OtlpBodyError: status.HTTP_400_BAD_REQUEST,
}

_RECORDING_ERRORS = {
    RecordingUploadError: status.HTTP_400_BAD_REQUEST,
    UnsupportedRecordingFormat: status.HTTP_415_UNSUPPORTED_MEDIA_TYPE,
    PendingRecordingsFull: status.HTTP_507_INSUFFICIENT_STORAGE,
    PendingRecordingConflict: status.HTTP_409_CONFLICT,
    RecordingTooLargeError: status.HTTP_413_CONTENT_TOO_LARGE,
}


def connection_settings(origin: str, token: str) -> list[tuple[str, list[str]]]:
    """Copy-ready environment settings for each way of sending calls, most common first."""
    return [
        ("LiveKit Agents (no code change)", [f"LIVEKIT_OBSERVABILITY_URL={origin}/ingest/livekit/{token}"]),
        ("Python integration (Pipecat, or LiveKit via finchvox.livekit.init)", [
            f"FINCHVOX_URL={origin}", f"FINCHVOX_UPLOAD_TOKEN={token}",
        ]),
        ("Any OpenTelemetry exporter (OTLP/HTTP, protobuf)", [
            f"OTEL_EXPORTER_OTLP_ENDPOINT={origin}/ingest/otlp",
            "OTEL_EXPORTER_OTLP_PROTOCOL=http/protobuf",
            f"OTEL_EXPORTER_OTLP_HEADERS=Authorization=Bearer%20{token}",
        ]),
    ]


def connection_snippets(origin: str, token: str) -> str:
    """The same settings as plain text, for the CLI."""
    return "\n\n".join(
        f"{title}:\n" + "\n".join(f"  {line}" for line in lines)
        for title, lines in connection_settings(origin, token)
    )


def deployment_key(name: str) -> str:
    """The storage key for an upload credential's deployment name."""
    return f"upload:{name}"


def _deployment(request: Request) -> str:
    return deployment_key(request.state.identity.name)


def _trace(trace_id: str) -> str:
    if not _TRACE_ID.fullmatch(trace_id):
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "trace_id must be 32 lowercase hex characters")
    return trace_id


async def _json_body(request: Request) -> object:
    try:
        return await request.json()
    except _INVALID_JSON_ERRORS:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "Invalid JSON") from None


def _add_otlp_route(app: FastAPI, path: str, handler: Callable[[bytes, str | None, str], bytes]) -> None:
    async def receive(request: Request) -> Response:
        body = await request.body()
        try:
            content = await run_in_threadpool(
                handler, body, request.headers.get("content-encoding"), _deployment(request)
            )
        except tuple(_OTLP_ERRORS) as error:
            raise HTTPException(status_code=_OTLP_ERRORS[type(error)], detail=str(error)) from error
        except ExportUnavailable as error:
            raise HTTPException(status_code=503, detail=str(error)) from error
        return Response(content=content, media_type=PROTOBUF_MEDIA_TYPE)

    app.add_api_route(path, receive, methods=["POST"], max_body_size=MAX_OTLP_BYTES, include_in_schema=False)


def register_ingest_routes(
    app: FastAPI,
    *,
    otlp: OtlpHttpReceiver,
    recordings: LiveKitRecordingReceiver,
    chunks: AudioHandler,
    store_environment: Callable[[str, object, str], None],
    store_recording: Callable[[str, Path, str], None],
    staging_dir: Path,
) -> None:
    handlers = {"traces": otlp.receive_traces, "logs": otlp.receive_logs, "metrics": otlp.receive_metrics}
    for signal in _SIGNALS:
        _add_otlp_route(app, f"/ingest/otlp/v1/{signal}", handlers[signal])
        _add_otlp_route(app, f"/ingest/livekit/observability/{signal}/otlp/v0", handlers[signal])

    @app.get("/ingest/v1/whoami")
    async def whoami(request: Request):
        """Let a worker confirm its credential at startup."""
        return {"deployment": request.state.identity.name}

    @app.put("/ingest/v1/calls/{trace_id}/environment", max_body_size=MAX_JSON_BODY_BYTES)
    async def receive_environment(trace_id: str, request: Request):
        trace_id = _trace(trace_id)
        payload = await _json_body(request)
        try:
            await run_in_threadpool(store_environment, trace_id, payload, _deployment(request))
        except FileNotFoundError as error:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "Call was deleted") from error
        return Response(status_code=status.HTTP_204_NO_CONTENT)

    @app.put(
        "/ingest/v1/calls/{trace_id}/recording",
        max_body_size=MAX_FINAL_AUDIO_FILE_SIZE + UPLOAD_BODY_MARGIN_BYTES,
    )
    async def receive_recording(
        trace_id: str, request: Request, audio: Annotated[UploadFile, File(description="The whole call recording")],
    ):
        trace_id = _trace(trace_id)
        extension = Path(audio.filename or "audio.wav").suffix.lower() or ".wav"
        if extension not in ALLOWED_FINAL_AUDIO_FORMATS:
            raise HTTPException(status.HTTP_415_UNSUPPORTED_MEDIA_TYPE, f"Unsupported recording format: {extension}")
        try:
            async with stage_final_recording(staging_dir, audio, extension, MAX_FINAL_AUDIO_FILE_SIZE) as (path, _):
                await run_in_threadpool(store_recording, trace_id, path, _deployment(request))
        except FileNotFoundError as error:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "Call was deleted") from error
        except RecordingTooLargeError as error:
            raise HTTPException(status.HTTP_413_CONTENT_TOO_LARGE, str(error)) from error
        return Response(status_code=status.HTTP_204_NO_CONTENT)

    @app.put(
        "/ingest/v1/calls/{trace_id}/recording/parts/{number}",
        max_body_size=MAX_AUDIO_FILE_SIZE + UPLOAD_BODY_MARGIN_BYTES,
    )
    async def receive_recording_part(
        trace_id: str,
        number: int,
        request: Request,
        audio: Annotated[UploadFile, File(description="One WAV part of the recording")],
        metadata: Annotated[str, Form(description="JSON: sample_rate, num_channels, timestamp, timing_events")],
    ):
        """Store one numbered part. Parts arrive during the call, so a crash keeps what was sent."""
        trace_id = _trace(trace_id)
        if not 0 <= number < 100_000:
            raise HTTPException(status.HTTP_400_BAD_REQUEST, "Part number must be between 0 and 99999")
        try:
            details = json.loads(metadata)
        except _INVALID_JSON_ERRORS:
            raise HTTPException(status.HTTP_400_BAD_REQUEST, "Invalid JSON metadata") from None
        if not isinstance(details, dict):
            raise HTTPException(status.HTTP_400_BAD_REQUEST, "Metadata must be a JSON object")
        missing = [field for field in ("timestamp", "sample_rate", "num_channels") if field not in details]
        if missing:
            raise HTTPException(status.HTTP_400_BAD_REQUEST, f"Missing required metadata fields: {missing}")
        if Path(audio.filename or "part.wav").suffix.lower() not in ALLOWED_AUDIO_FORMATS:
            raise HTTPException(status.HTTP_415_UNSUPPORTED_MEDIA_TYPE, "Recording parts must be WAV")
        data = await audio.read(MAX_AUDIO_FILE_SIZE + 1)
        if len(data) > MAX_AUDIO_FILE_SIZE:
            raise HTTPException(status.HTTP_413_CONTENT_TOO_LARGE, f"Part is larger than {MAX_AUDIO_FILE_SIZE} bytes")
        stored = deployment_storage_id(_deployment(request), trace_id)
        try:
            saved = await chunks.save_audio_chunk(stored, number, data, {**details, "chunk_number": number})
        except DeletedRecordingError as error:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "Call was deleted") from error
        if saved is None:
            raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, "Could not save the recording part")
        return Response(status_code=status.HTTP_204_NO_CONTENT)

    @app.post("/ingest/v1/calls/{trace_id}/recording/complete", max_body_size=1024)
    async def complete_recording(trace_id: str, request: Request):
        """Finish the parts now. Without this, idle parts are finished on a timer."""
        stored = deployment_storage_id(_deployment(request), _trace(trace_id))
        await run_in_threadpool(chunks.complete, stored)
        return Response(status_code=status.HTTP_204_NO_CONTENT)

    async def queue_report(receive) -> JSONResponse:
        try:
            await receive()
        except tuple(_RECORDING_ERRORS) as error:
            raise HTTPException(status_code=_RECORDING_ERRORS[type(error)], detail=str(error)) from error
        except (OSError, duckdb.IOException) as error:
            logger.exception("Could not save pending LiveKit recording")
            raise HTTPException(status_code=503, detail="Recording upload is temporarily unavailable") from error
        return JSONResponse(status_code=status.HTTP_202_ACCEPTED, content={"status": "accepted"})

    report_limit = MAX_FINAL_AUDIO_FILE_SIZE + 2 * MAX_JSON_BODY_BYTES + UPLOAD_BODY_MARGIN_BYTES

    @app.post("/ingest/livekit/observability/recordings/v0", max_body_size=report_limit, include_in_schema=False)
    async def receive_sdk_report(
        request: Request,
        header: Annotated[UploadFile, File()],
        chat_history: Annotated[UploadFile | None, File()] = None,
        audio: Annotated[UploadFile | None, File()] = None,
    ):
        return await queue_report(lambda: recordings.receive(header, chat_history, audio, _deployment(request)))

    @app.post("/ingest/v1/livekit/session-report", max_body_size=report_limit)
    async def receive_session_report(
        request: Request,
        report: Annotated[UploadFile, File(description="The LiveKit SessionReport as JSON")],
        audio: Annotated[UploadFile | None, File(description="The session recording")] = None,
    ):
        """Attach a SessionReport and recording once the job's traces arrive."""
        return await queue_report(lambda: recordings.receive_json_report(report, audio, _deployment(request)))
