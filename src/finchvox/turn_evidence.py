"""Timing-only evidence for a single saved LiveKit agent turn."""

from collections import defaultdict
from dataclasses import dataclass
from math import isfinite
from urllib.parse import quote

from finchvox.adapters import get_adapter

MAX_TURN_STEPS = 50


@dataclass
class TurnTimings:
    reply_latency: float | None
    transcription: float | None
    end_of_turn: float | None
    turn_hook: float | None
    queue_wait: float | None


@dataclass
class TurnStep:
    span_id: str
    name: str
    category: str
    relative_time_ms: float | None
    duration_ms: float | None
    first_output_ms: float | None
    is_error: bool
    trace_url: str


@dataclass
class TurnEvidence:
    span_id: str
    trace_url: str
    relative_time_ms: float | None
    duration_ms: float | None
    timings_ms: TurnTimings
    step_count: int
    steps: list[TurnStep]


def _milliseconds(seconds: float | None) -> float | None:
    if seconds is not None and isfinite(seconds) and seconds >= 0:
        return seconds * 1000
    return None


def _start(span: dict) -> int | None:
    value = span.get("start_time_unix_nano")
    return int(value) if value else None


def _relative_time(span: dict, origin: int | None) -> float | None:
    start = _start(span)
    if start is None or origin is None:
        return None
    return (start - origin) / 1_000_000


def _duration(span: dict) -> float | None:
    start = _start(span)
    end = span.get("end_time_unix_nano")
    if start is not None and end and int(end) >= start:
        return (int(end) - start) / 1_000_000
    return None


def _descendants(spans: list[dict], turn_id: str) -> list[dict]:
    by_parent = defaultdict(list)
    for span in spans:
        if span.get("span_id_hex"):
            by_parent[span.get("parent_span_id_hex")].append(span)

    seen = {turn_id}
    pending = [turn_id]
    descendants = []
    while pending:
        for child in by_parent[pending.pop()]:
            child_id = child["span_id_hex"]
            if child_id not in seen:
                seen.add(child_id)
                pending.append(child_id)
                descendants.append(child)
    return sorted(
        descendants, key=lambda span: (_start(span) is None, _start(span) or 0)
    )


def build_turn_evidence(
    spans: list[dict], session_id: str, span_id: str
) -> TurnEvidence | None:
    target = next(
        (
            span
            for span in spans
            if span.get("span_id_hex") == span_id and span.get("name") == "agent_turn"
        ),
        None,
    )
    if target is None:
        return None

    adapter = get_adapter(spans)
    turn_url = f"/sessions/{quote(session_id, safe='')}#trace?span="
    origin = min(
        (start for span in spans if (start := _start(span)) is not None), default=None
    )
    normalized = adapter.normalize_span(target)["_normalized"]
    timings = TurnTimings(
        reply_latency=_milliseconds(normalized.get("e2e_latency_seconds")),
        transcription=_milliseconds(normalized.get("transcription_delay_seconds")),
        end_of_turn=_milliseconds(normalized.get("end_of_turn_delay_seconds")),
        turn_hook=_milliseconds(normalized.get("on_user_turn_completed_delay_seconds")),
        queue_wait=_milliseconds(normalized.get("queue_wait_seconds")),
    )
    steps = []
    step_count = 0
    for span in _descendants(spans, span_id):
        fields = adapter.normalize_span(span)["_normalized"]
        category = fields["category"]
        if fields["hidden"] or category not in {"llm", "tts", "tool"}:
            continue
        step_count += 1
        if len(steps) == MAX_TURN_STEPS:
            continue
        child_id = span["span_id_hex"]
        first_output = fields.get("ttfb_seconds") if category != "tool" else None
        steps.append(
            TurnStep(
                span_id=child_id,
                name=span["name"],
                category=category,
                relative_time_ms=_relative_time(span, origin),
                duration_ms=_duration(span),
                first_output_ms=_milliseconds(first_output),
                is_error=fields["is_error"],
                trace_url=turn_url + quote(child_id, safe=""),
            )
        )
    return TurnEvidence(
        span_id=span_id,
        trace_url=turn_url + quote(span_id, safe=""),
        relative_time_ms=_relative_time(target, origin),
        duration_ms=_duration(target),
        timings_ms=timings,
        step_count=step_count,
        steps=steps,
    )
