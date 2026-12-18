"""A compact, timing-only summary of one saved LiveKit call.

The summary is the quick view an integration asks for before opening a replay:
how long the call ran, which service and models it used, how many replies the
caller heard, and which reply was slowest. It does not return caller or agent
text. The one content field, the agent's instruction updates, is added only
when the caller holds a content credential, and it is bounded in count and
length.

Everything is projected through an explicit allowlist. Saved spans supply the
timings, models, labels and recording state; the LiveKit session report
supplies the turn settings and instruction updates. Nothing here builds the
full analysis records or the exchange view. Dropped drafts are counted by the
same rule as the exchange view, without reading the saved model payloads.
"""

from math import isfinite
from typing import Literal, NotRequired, TypedDict

from loguru import logger
from obstore.exceptions import BaseError

from finchvox.adapters import get_adapter
from finchvox.analysis_records import AgentLabels
from finchvox.conversation import PARTLY_PLAYED
from finchvox.conversation_replay import conversation_messages
from finchvox.exchange_drafts import count_dropped_drafts
from finchvox.livekit_report import timestamp_to_unix_nano
from finchvox.metrics import Metrics
from finchvox.session import Session
from finchvox.trace_fields import (
    elapsed_ms,
    session_labels,
    session_url,
    span_trace_url,
    trace_bounds,
    unique_spans,
)

MODEL_SPANS = {"user_turn": "stt", "llm_request": "llm", "tts_request": "tts"}

# The report's options are the only place the turn settings come from. Each key
# is projected with the SDK's type; every other key in the report is ignored, so
# a string can never reach the timing response.
TURN_SETTINGS = {
    "min_endpointing_delay": "number",
    "max_endpointing_delay": "number",
    "allow_interruptions": "boolean",
    "min_interruption_duration": "number",
    "min_interruption_words": "whole number",
}
PREEMPTIVE_GENERATION = {
    "enabled": "boolean",
    "preemptive_tts": "boolean",
    "max_speech_duration": "number",
    "max_retries": "whole number",
}

MAX_INSTRUCTION_UPDATES = 20
MAX_INSTRUCTION_LENGTH = 2000


class SummaryModel(TypedDict):
    """One provider and requested model that a service kind used in the call."""

    provider: str | None
    request_model: str | None


class SummaryPreemptiveGeneration(TypedDict):
    """The preemptive reply settings; only ``enabled`` is set when the report had a bare flag."""

    enabled: bool | None
    preemptive_tts: NotRequired[bool | None]
    max_speech_duration: NotRequired[float | None]
    max_retries: NotRequired[int | None]


class SummaryTurnSettings(TypedDict):
    """The turn-taking settings that the LiveKit session report recorded."""

    min_endpointing_delay: float | None
    max_endpointing_delay: float | None
    allow_interruptions: bool | None
    min_interruption_duration: float | None
    min_interruption_words: int | None
    preemptive_generation: SummaryPreemptiveGeneration | None


class SummarySlowestReply(TypedDict):
    """The slowest reply in the call, where its timing came from, and its replay link."""

    latency_ms: float
    source: Literal["measured", "estimated"]
    span_id: str | None
    trace_url: str | None


class SummaryInstructionUpdate(TypedDict):
    """One change to the agent's instructions, with its text cut at the length limit."""

    time_unix_nano: int
    text: str
    truncated: bool


class CallSummary(TypedDict):
    """The JSON answer of the call summary route: timings, models and recording state for one call."""

    session_id: str
    duration_ms: float | None
    service_name: str | None
    service_version: str | None
    deployment_id: str | None
    labels: dict[str, str]
    models: dict[str, list[SummaryModel]]
    turn_settings: SummaryTurnSettings
    reply_count: int | None
    timed_reply_count: int | None
    interruptions: int | None
    dropped_drafts: int | None
    slowest_reply: SummarySlowestReply | None
    has_recording: bool | None
    session_url: str
    missing: dict[str, str]
    instructions: NotRequired[list[SummaryInstructionUpdate]]


def _text(value: object) -> str | None:
    """Short text that can be written as UTF-8, or None."""
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        value.encode("utf-8")
    except UnicodeEncodeError:
        return None
    return value


def _models(spans: list[dict]) -> dict[str, list[dict]]:
    """The provider and requested model each service kind used, without duplicates."""
    models: dict[str, list[dict]] = {category: [] for category in MODEL_SPANS.values()}
    seen: dict[str, set[tuple[str | None, str | None]]] = {
        category: set() for category in models
    }
    for span in spans:
        fields = span.get("_normalized", {})
        category = MODEL_SPANS.get(span["name"])
        if category not in models:
            continue
        provider = _text(fields.get("provider"))
        request_model = _text(fields.get("request_model"))
        if provider is None and request_model is None:
            continue
        key = (provider, request_model)
        if key in seen[category]:
            continue
        seen[category].add(key)
        models[category].append({"provider": provider, "request_model": request_model})
    return models


def _option(value: object, kind: str) -> bool | int | float | None:
    if kind == "boolean":
        return value if isinstance(value, bool) else None
    if kind == "whole number":
        return value if isinstance(value, int) and not isinstance(value, bool) else None
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    try:
        number = float(value)
    except OverflowError:
        return None
    return number if isfinite(number) else None


def _project_option(options: dict, key: str, kind: str, path: str, missing: dict) -> object:
    if key not in options:
        missing[path] = "not recorded in the session report"
        return None
    value = _option(options[key], kind)
    if value is None:
        missing[path] = f"the session report's value is not a {kind}"
    return value


def _turn_settings(report: dict | None, missing: dict) -> dict:
    """The report's turn settings, projected onto the timing-side allowlist."""
    settings: dict[str, object] = {key: None for key in TURN_SETTINGS}
    settings["preemptive_generation"] = None
    if report is None:
        missing["turn_settings"] = "no LiveKit session report is available"
        return settings
    options = report.get("options")
    if not isinstance(options, dict):
        missing["turn_settings"] = "the session report has no options"
        return settings

    for key, kind in TURN_SETTINGS.items():
        settings[key] = _project_option(
            options, key, kind, f"turn_settings.{key}", missing
        )
    preemptive = options.get("preemptive_generation")
    if preemptive is None:
        missing["turn_settings.preemptive_generation"] = "not recorded in the session report"
    elif isinstance(preemptive, bool):
        settings["preemptive_generation"] = {"enabled": preemptive}
    elif not isinstance(preemptive, dict):
        missing["turn_settings.preemptive_generation"] = (
            "the session report's value is not a mapping"
        )
    else:
        settings["preemptive_generation"] = {
            key: _project_option(
                preemptive,
                key,
                kind,
                f"turn_settings.preemptive_generation.{key}",
                missing,
            )
            for key, kind in PREEMPTIVE_GENERATION.items()
        }
    return settings


def _instruction_updates(report: dict | None, missing: dict) -> list[dict]:
    """The agent's instruction updates, bounded in count and length.

    Only ``agent_config_update`` history items carry instructions. Text is cut
    at ``MAX_INSTRUCTION_LENGTH`` and marked ``truncated``; past
    ``MAX_INSTRUCTION_UPDATES`` the rest are left out with a reason in
    ``missing``. Nothing here reads a transcript or a model request.
    """
    if report is None:
        missing["instructions"] = "no LiveKit session report is available"
        return []
    history = report.get("chat_history")
    items = history.get("items", []) if isinstance(history, dict) else history
    updates = []
    for item in items if isinstance(items, list) else []:
        if not isinstance(item, dict) or item.get("type") != "agent_config_update":
            continue
        text = _text(item.get("instructions"))
        if text is None:
            continue
        updates.append(
            {
                "time_unix_nano": timestamp_to_unix_nano(item.get("created_at")),
                "text": text[:MAX_INSTRUCTION_LENGTH],
                "truncated": len(text) > MAX_INSTRUCTION_LENGTH,
            }
        )
    if len(updates) > MAX_INSTRUCTION_UPDATES:
        missing["instructions"] = (
            f"only the first {MAX_INSTRUCTION_UPDATES} of {len(updates)} "
            "instruction updates are included"
        )
        del updates[MAX_INSTRUCTION_UPDATES:]
    if not updates:
        missing.setdefault("instructions", "no instruction updates were recorded")
    return updates


def _slowest_reply(metrics: Metrics, session_id: str, link_origin: str) -> dict | None:
    """The slowest reply, measured or estimated, with its source and replay link."""
    measured = metrics.reply_measurements()
    measured_turns = {point.span_id for point in measured if point.span_id}
    candidates = [
        (measurement, "measured") for measurement in measured
    ] + [
        (measurement, "estimated")
        for measurement in metrics.estimated_reply_measurements()
        if measurement.span_id not in measured_turns
    ]
    if not candidates:
        return None
    # A measured value wins a tie with the estimate for the same reply.
    measurement, source = max(
        candidates,
        key=lambda candidate: (candidate[0].latency_ms, candidate[1] == "measured"),
    )
    span_id = measurement.span_id or None
    return {
        "latency_ms": measurement.latency_ms,
        "source": source,
        "span_id": span_id,
        "trace_url": link_origin + span_trace_url(session_id, span_id) if span_id else None,
    }


def _has_recording(session: Session, missing: dict) -> bool | None:
    recording = session.finalized_recording()
    if recording is None:
        return False
    try:
        return recording.size() > 0
    except FileNotFoundError:
        return False
    except (BaseError, OSError):
        logger.exception("Could not check the recording for the call summary")
        missing["has_recording"] = "recording storage could not be read"
        return None


def read_call_summary(
    session: Session, *, include_instructions: bool = False, link_origin: str = "",
) -> dict | None:
    """Project one saved LiveKit call into its timing-only summary.

    Returns ``None`` when the saved spans are not LiveKit's, so the route can
    answer 404. ``include_instructions`` adds the agent's instruction updates;
    the caller must already have checked for a content credential.
    ``link_origin`` prefixes replay links for a client outside the browser.
    """
    spans = unique_spans(session.get_spans())
    adapter = get_adapter(spans)
    if adapter.get_platform() != "livekit":
        return None

    normalized = adapter.normalize_spans(spans)
    report = session.livekit_report()
    _, history = conversation_messages(normalized, report)
    metrics = Metrics(normalized, report_messages=history)
    counts = metrics.livekit_turn_counts()
    origin, end = trace_bounds(normalized)

    missing: dict[str, str] = {}
    duration_ms = elapsed_ms(origin, end)
    if duration_ms is None:
        missing["duration_ms"] = "the trace has no start and end timestamps"

    service = session_labels(normalized)
    for key, value in service.items():
        if value is None:
            missing[key] = "no saved span recorded it"

    models = _models(normalized)
    for category, entries in models.items():
        if not entries:
            missing[f"models.{category}"] = (
                "no saved span recorded a provider or request model"
            )

    reply_count = counts["replies"] if counts else None
    timed_reply_count = counts["timed_replies"] if counts else None
    if counts is None:
        for key in ("reply_count", "timed_reply_count", "interruptions", "dropped_drafts"):
            missing[key] = "no LiveKit agent turn spans are available"

    slowest = _slowest_reply(metrics, session.session_id, link_origin)
    if slowest is None:
        missing["slowest_reply"] = "no reply timing is available"

    instructions = _instruction_updates(report, missing) if include_instructions else None

    summary = {
        "session_id": session.session_id,
        "duration_ms": duration_ms,
        "service_name": service["service_name"],
        "service_version": service["service_version"],
        "deployment_id": service["deployment_id"],
        "labels": AgentLabels.read({span["span_id_hex"]: span for span in normalized if span.get("span_id_hex")}).trace,
        "models": models,
        "turn_settings": _turn_settings(report, missing),
        "reply_count": reply_count,
        "timed_reply_count": timed_reply_count,
        "interruptions": counts[PARTLY_PLAYED] if counts else None,
        "dropped_drafts": count_dropped_drafts(normalized) if counts else None,
        "slowest_reply": slowest,
        "has_recording": _has_recording(session, missing),
        "session_url": link_origin + session_url(session.session_id),
        "missing": missing,
    }
    if instructions is not None:
        summary["instructions"] = instructions
    return summary
