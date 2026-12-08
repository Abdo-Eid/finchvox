"""Shared facts about saved spans, independent of replay and the analysis index."""

from math import isfinite

MAX_TIMESTAMP = 2**63 - 1
TURN_STAGE_FIELDS = {
    "transcription": ("transcription_delay_seconds", "transcription_delay_ms"),
    "endpointing": ("end_of_turn_delay_seconds", "end_of_turn_delay_ms"),
    "turn_hook": ("on_user_turn_completed_delay_seconds", "turn_hook_ms"),
    "queue_wait": ("queue_wait_seconds", "queue_wait_ms"),
}


def timestamp_nano(value: object) -> int | None:
    if isinstance(value, bool) or not isinstance(value, int | str) or value == "":
        return None
    timestamp = int(value)
    return timestamp if 0 < timestamp <= MAX_TIMESTAMP else None


def trace_bounds(spans: list[dict]) -> tuple[int | None, int | None]:
    starts = (timestamp_nano(span.get("start_time_unix_nano")) for span in spans)
    ends = (timestamp_nano(span.get("end_time_unix_nano")) for span in spans)
    return (
        min((start for start in starts if start is not None), default=None),
        max((end for end in ends if end is not None), default=None),
    )


def elapsed_ms(start: int | None, end: int | None) -> float | None:
    if start is None or end is None or end < start:
        return None
    return (end - start) / 1_000_000


def milliseconds(value: object) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        ms = float(value) * 1000
    except (TypeError, ValueError, OverflowError):
        return None
    return ms if isfinite(ms) and ms >= 0 else None


def span_reply_latency_ms(span: dict) -> float | None:
    fields = span.get("_normalized", {})
    if "e2e_latency_seconds" in fields:
        return milliseconds(fields["e2e_latency_seconds"])
    # Support Pipecat and older callers that pass raw spans directly to Metrics.
    attributes = {attribute.get("key"): attribute.get("value", {}) for attribute in span.get("attributes", [])}
    for key in ("turn.user_bot_latency_seconds", "lk.e2e_latency"):
        value = attributes.get(key, {})
        for kind in ("double_value", "int_value"):
            if (number := milliseconds(value.get(kind))) is not None:
                return number
    return None


def span_timing(span: dict, origin: int | None) -> dict:
    start = timestamp_nano(span.get("start_time_unix_nano"))
    end = timestamp_nano(span.get("end_time_unix_nano"))
    fields = span["_normalized"]
    return {
        "start_time_unix_nano": start,
        "end_time_unix_nano": end,
        "relative_time_ms": elapsed_ms(origin, start),
        "duration_ms": elapsed_ms(start, end),
        "first_output_ms": (
            milliseconds(fields.get("ttfb_seconds")) if fields["category"] in ("llm", "tts") else None
        ),
        "reply_latency_ms": span_reply_latency_ms(span) if fields["is_reply"] else None,
        **{name: milliseconds(fields.get(key)) for key, name in TURN_STAGE_FIELDS.values()},
    }


def span_labels(span: dict) -> dict[str, str | None]:
    resource = {
        attribute.get("key"): value
        for attribute in span.get("resource", {}).get("attributes", [])
        if isinstance(value := attribute.get("value", {}).get("string_value"), str)
        and value.strip()
    }
    deployment = span.get("_normalized", {}).get("deployment_id")
    return {
        "service_name": resource.get("service.name") or None,
        "service_version": resource.get("service.version") or None,
        "deployment_id": deployment if isinstance(deployment, str) and deployment else None,
    }


def session_labels(spans: list[dict]) -> dict[str, str | None]:
    labels = [span_labels(span) for span in spans]
    agent_roots = [
        row for span, row in zip(spans, labels, strict=True) if span.get("name") == "agent_session"
    ]
    candidates = agent_roots or labels
    service = _unambiguous_label(candidates, "service_name")
    # A root deployment ID can be meaningful without a service name. In a
    # partial trace, only associate a deployment with a known emitting service.
    matching = [row for row in candidates if service is not None and row["service_name"] == service]
    return {
        "service_name": service,
        "service_version": _unambiguous_label(matching, "service_version"),
        "deployment_id": _unambiguous_label(agent_roots if service is None else matching, "deployment_id"),
    }


def _unambiguous_label(labels: list[dict[str, str | None]], field: str) -> str | None:
    values = {row[field] for row in labels if row[field] is not None}
    return values.pop() if len(values) == 1 else None


def unique_spans(spans: list[dict]) -> list[dict]:
    """Use the first saved copy of each span ID; keep records without IDs."""
    unique = []
    seen = set()
    for span in spans:
        span_id = span.get("span_id_hex")
        if span_id:
            if span_id in seen:
                continue
            seen.add(span_id)
        unique.append(span)
    return unique
