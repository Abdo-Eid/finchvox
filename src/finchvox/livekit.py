"""Send LiveKit Agents calls to Finchvox through LiveKit's documented hooks.

Most agents need no code: set ``LIVEKIT_OBSERVABILITY_URL`` to the LiveKit
address Finchvox shows for a deployment. This module is the alternative that
does not depend on that setting::

    import finchvox.livekit

    finchvox.livekit.init(service_name="my-agent")   # FINCHVOX_URL, FINCHVOX_UPLOAD_TOKEN

    @server.rtc_session(on_session_end=finchvox.livekit.on_session_end)
    async def entrypoint(ctx): ...

Traces and logs go to Finchvox's OTLP/HTTP endpoint. At session end, the
SessionReport and recording are queued in Finchvox until the job's traces
arrive, exactly like the SDK's own session-end upload.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
from importlib.metadata import version
from pathlib import Path
from typing import TYPE_CHECKING, Any

import aiohttp
from opentelemetry.sdk.trace import SpanProcessor

from finchvox import labels as label_rules
from finchvox import measurements
from finchvox.client import Connection
from finchvox.environment import EnvironmentSpanProcessor, capture_environment

if TYPE_CHECKING:
    from opentelemetry.sdk._logs import LoggerProvider
    from opentelemetry.sdk.trace import TracerProvider

logger = logging.getLogger(__name__)

# A slow or stopped Finchvox must not hold up the agent's exports.
_OTLP_TIMEOUT_SECONDS = 1.0
# Bound an unresponsive server without imposing a short total deadline on
# transmitting a large recording.
_UPLOAD_TIMEOUT = aiohttp.ClientTimeout(total=300, connect=3, sock_read=5)

_tracer_provider: TracerProvider | None = None
_logger_provider: LoggerProvider | None = None
_connection: Connection | None = None


class _JobSpanProcessor(SpanProcessor):
    """Stamp the job's IDs on every span, as LiveKit does when it uploads.

    LiveKit stamps ``job_id`` and ``room_id`` only when it uploads somewhere (Cloud,
    or ``LIVEKIT_OBSERVABILITY_URL``), so without this a self-hosted or terminal call
    on this path would carry them only on the spans that set them explicitly.
    """

    def on_start(self, span, parent_context=None) -> None:
        try:
            from livekit.agents import get_job_context

            if (ctx := get_job_context(required=False)) is not None:
                span.set_attributes({"job_id": ctx.job.id, "room_id": ctx.job.room.sid})
        except Exception:
            # Runs as each span starts in the live call, so it must never raise into it.
            logger.exception("Could not add the job ID to a Finchvox span")


def init(
    service_name: str = "livekit-agents",
    *,
    url: str | None = None,
    token: str | None = None,
    metadata: dict[str, str] | None = None,
    capture_logs: bool = True,
    allow_pii: bool | None = None,
) -> TracerProvider:
    """Send this agent's traces and logs to Finchvox.

    Span content (transcripts, tool arguments and results, response text) is
    kept by default, so replay can show it. ``allow_pii=False``, or
    ``LIVEKIT_TELEMETRY_ALLOW_PII=0`` when ``allow_pii`` isn't passed, strips it.
    This does not redact separately exported logs, uploaded session reports, or
    recordings.

    Args:
        service_name: Name identifying this agent in traces. The default matches
            the one LiveKit uses for its own uploads.
        url: Finchvox origin. Defaults to ``FINCHVOX_URL``, then http://127.0.0.1:3000.
        token: Upload credential. Defaults to ``FINCHVOX_UPLOAD_TOKEN``.
        metadata: Extra attributes LiveKit adds to its spans. Keys named
            ``finchvox.label.<key>`` become labels analysis can group by, such as
            ``{"finchvox.label.prompt_version": "3"}``. The release itself is
            ``service.version``, best stamped by the build in ``OTEL_RESOURCE_ATTRIBUTES``.
        capture_logs: Also export stdlib logs, with their active trace context.
        allow_pii: Keep transcripts and tool payloads in spans. ``None`` follows
            ``LIVEKIT_TELEMETRY_ALLOW_PII``, and keeps them when it's unset.

    Returns:
        The tracer provider, for callers that flush or shut it down themselves.
    """
    global _tracer_provider, _connection

    from livekit.agents.telemetry import set_tracer_provider
    from opentelemetry.sdk.resources import SERVICE_NAME, Resource
    from opentelemetry.sdk.trace import TracerProvider
    from opentelemetry.sdk.trace.export import BatchSpanProcessor

    if observability_url := os.environ.get("LIVEKIT_OBSERVABILITY_URL"):
        logger.warning(
            f"LIVEKIT_OBSERVABILITY_URL is set ({observability_url}), so LiveKit also "
            "uploads this agent's traces and logs there. If it points at Finchvox, use "
            "either finchvox.livekit.init() or LIVEKIT_OBSERVABILITY_URL, not both: with "
            "both, every span reaches Finchvox twice."
        )

    target = Connection.resolve(url, token)
    tracer_provider = TracerProvider(resource=Resource.create({SERVICE_NAME: service_name}))
    tracer_provider.add_span_processor(_JobSpanProcessor())
    tracer_provider.add_span_processor(BatchSpanProcessor(target.span_exporter(timeout=_OTLP_TIMEOUT_SECONDS)))

    # Feeds the Environment tab: OS, Python and installed package versions.
    capture_environment()
    tracer_provider.add_span_processor(EnvironmentSpanProcessor(target))

    set_tracer_provider(tracer_provider, metadata=metadata, allow_pii=allow_pii)

    if capture_logs:
        _setup_log_export(service_name, target)

    _tracer_provider = tracer_provider
    _connection = target
    target.check_in_background()
    logger.info(
        f"Finchvox v{version('finchvox')} LiveKit initialized with service_name='{service_name}', "
        f"url='{target.url}', capture_logs={capture_logs}, allow_pii={allow_pii}"
    )
    return tracer_provider


def _setup_log_export(service_name: str, target: Connection):
    """Export stdlib/LiveKit logs to Finchvox.

    OpenTelemetry's LoggingHandler reads the *current* span context at emit
    time, so logs produced while LiveKit spans are active arrive at Finchvox
    with matching trace/span IDs and can be synchronized with the replay UI.
    """
    global _logger_provider

    root_logger = logging.getLogger()
    if any(getattr(handler, "_finchvox_livekit_handler", False) for handler in root_logger.handlers):
        return _logger_provider

    handler, _logger_provider = target.log_handler(service_name, timeout=_OTLP_TIMEOUT_SECONDS)
    handler._finchvox_livekit_handler = True
    root_logger.addHandler(handler)
    return _logger_provider


def flush(tracer_provider: TracerProvider | None = None, timeout_millis: int = 30000) -> bool:
    """Flush traces and logs queued for Finchvox.

    Without an argument, flushes the provider ``init()`` created. Returns True
    when everything was sent, including when there is nothing to flush.
    """
    tracer_provider = tracer_provider or _tracer_provider
    if tracer_provider is None:
        return True
    trace_ok = tracer_provider.force_flush(timeout_millis=timeout_millis)
    log_ok = _logger_provider.force_flush(timeout_millis=timeout_millis) if _logger_provider is not None else True
    return bool(trace_ok and log_ok)


def _report_to_dict(report: Any) -> dict[str, Any]:
    if isinstance(report, dict):
        return report
    for method, kwargs in (("to_dict", {}), ("model_dump", {"mode": "json"})):
        if hasattr(report, method):
            value = getattr(report, method)(**kwargs)
            if isinstance(value, dict):
                return value
    raise TypeError("report must be a dict or expose to_dict()/model_dump()")


async def upload_session_artifacts(
    report: Any,
    *,
    audio_path: str | Path | None = None,
    url: str | None = None,
    token: str | None = None,
) -> None:
    """Send a LiveKit SessionReport and its recording to Finchvox.

    Finchvox keeps them until the traces for the report's job arrive, then
    attaches them to that call. ``audio_path`` defaults to the report's
    ``audio_recording_path``.

    Args:
        report: A LiveKit ``SessionReport`` (or its dictionary form).
        audio_path: A recording to send instead of the report's.
        url: Finchvox origin. Defaults to the one ``init()`` used.
        token: Upload credential. Defaults to the one ``init()`` used.
    """
    target = _connection if url is None and token is None and _connection else Connection.resolve(url, token)
    report_dict = _report_to_dict(report)
    report_audio = report_dict.get("audio_recording_path") or report_dict.get("audioRecordingPath")
    if audio_path is None:
        audio_path = report_audio
    elif report_audio and Path(audio_path) != Path(report_audio):
        # The SDK timestamp describes its own file, not the replacement.
        report_dict = {**report_dict, "audio_recording_started_at": None}

    form = aiohttp.FormData()
    form.add_field("report", json.dumps(report_dict), filename="report.json", content_type="application/json")
    recording = Path(audio_path).expanduser() if audio_path else None
    async with aiohttp.ClientSession(timeout=_UPLOAD_TIMEOUT, headers=target.headers) as session:
        if recording is not None and recording.is_file():
            with recording.open("rb") as audio:
                form.add_field("audio", audio, filename=recording.name, content_type="application/octet-stream")
                async with session.post(f"{target.url}/ingest/v1/livekit/session-report", data=form) as response:
                    response.raise_for_status()
        else:
            async with session.post(f"{target.url}/ingest/v1/livekit/session-report", data=form) as response:
                response.raise_for_status()


async def finalize_session(ctx: Any, *, audio_path: str | Path | None = None) -> bool:
    """Send a finished LiveKit job's report and recording to Finchvox.

    Use this inside your own ``on_session_end``. If you have none, pass
    ``on_session_end`` below to ``@server.rtc_session`` instead.

    It builds the session report, flushes traces, and uploads the report and
    recording. It also schedules one more flush for the spans LiveKit ends after
    ``on_session_end``. Errors are logged, never raised, so Finchvox cannot break
    the job's shutdown.

    Returns:
        Whether Finchvox accepted the upload.
    """

    async def flush_late_spans() -> None:
        try:
            async with asyncio.timeout(10):
                if not await asyncio.to_thread(flush):
                    logger.warning("Finchvox could not flush all queued telemetry")
        except TimeoutError:
            logger.warning("Stopped waiting for the Finchvox telemetry flush after 10 seconds")
        except Exception:
            logger.exception("Could not flush Finchvox telemetry")

    try:
        ctx.add_shutdown_callback(flush_late_spans)
        report = ctx.make_session_report()
        await flush_late_spans()
        await upload_session_artifacts(report, audio_path=audio_path)
        return True
    except Exception:
        # Runs during the job's shutdown, so observability must never break it.
        logger.exception("Could not send the session to Finchvox")
        return False


async def on_session_end(ctx: Any) -> None:
    """Ready-made LiveKit callback: ``@server.rtc_session(on_session_end=...)``.

    Together with ``finchvox.livekit.init()`` this is the whole Finchvox setup.
    """
    await finalize_session(ctx)


def record_measurement(
    name: str,
    value: float,
    *,
    id: str | int | None = None,
    unit: str | None = None,
    labels: dict[str, str | int | bool] | None = None,
) -> bool:
    """Record a fact Finchvox can't see, such as ``booking_confirmed``, on the current span.

    Call it where the fact becomes true, inside a tool or ``on_session_end``:
    both run in a span LiveKit records. It adds a ``finchvox.measurement`` span
    event, which agents on ``LIVEKIT_OBSERVABILITY_URL`` can add themselves with
    the OpenTelemetry API. Finchvox counts it in the ``measurements`` dataset.

    Args:
        name: A lowercase letter, then lowercase letters, digits, ``_`` and ``.``;
            ``finchvox.`` and ``lk.`` are reserved.
        value: A finite number, such as 1 for "it happened" or an amount.
        id: Your own ID for what was measured, such as an order number. Finchvox
            only counts distinct IDs, never shows them, so a retry recorded twice
            counts once. Put per-record values here, not in labels.
        unit: Optional, such as ``EGP``.
        labels: Up to 8 short values to group by, such as ``{"branch": "nasr-city"}``.
            Anyone with a timing or content key can read them, and Finchvox doesn't
            inspect them, so keep personal data out.

    Returns:
        Whether the event was added. It never raises into the agent.
    """
    try:
        from opentelemetry import trace

        attributes = measurements.event_attributes(name, value, id=id, unit=unit, labels=labels)
        if reason := measurements.problem(attributes):
            logger.warning(f"Finchvox would skip measurement {name!r}: {reason}")
            return False
        if dropped := measurements.parse(attributes).dropped_labels:
            logger.warning(
                f"Finchvox will drop label(s) {', '.join(dropped)} of measurement {name!r}: keys must match "
                f"{label_rules.KEY_PATTERN}, at most {label_rules.MAX_LABELS} labels, and values must be text "
                f"up to {label_rules.MAX_LENGTH} characters, a whole number or true/false"
            )
        span = trace.get_current_span()
        if not span.is_recording():
            logger.warning(
                f"Dropped Finchvox measurement {name!r}: no recording span. Call it inside a tool or "
                "on_session_end, where LiveKit records a span."
            )
            return False
        span.add_event(measurements.EVENT_NAME, attributes)
        return True
    except Exception:
        logger.exception("Could not record the Finchvox measurement")
        return False


def session_report_json(report: Any) -> str:
    """Serialize a LiveKit SessionReport in a predictable, readable form."""
    return json.dumps(_report_to_dict(report), indent=2, ensure_ascii=False)


__all__ = [
    "finalize_session", "flush", "init", "on_session_end", "record_measurement", "upload_session_artifacts",
]
