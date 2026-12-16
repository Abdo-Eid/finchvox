"""Project saved LiveKit evidence into the records used by local analysis."""

from dataclasses import dataclass
from math import isfinite

from finchvox import labels as label_rules
from finchvox import measurements
from finchvox.adapters import get_adapter
from finchvox.analysis_schema import (
    MeasurementRecord,
    SpanRecord,
    TraceRecord,
    TurnRecord,
)
from finchvox.conversation import Conversation, agent_turn_status
from finchvox.livekit_report import report_messages
from finchvox.metrics import Metrics, ReplyMeasurement
from finchvox.trace_fields import (
    TURN_STAGE_FIELDS,
    elapsed_ms,
    milliseconds,
    session_labels,
    span_labels,
    span_timing,
    timestamp_nano,
    trace_bounds,
    unique_spans,
)

_TURN_NAMES = ("user_turn", "agent_turn")
_UNKNOWN_LABELS = {"service_name": None, "service_version": None, "deployment_id": None}


@dataclass(frozen=True)
class AnalysisRecords:
    trace: TraceRecord
    turns: list[TurnRecord]
    spans: list[SpanRecord]
    measurements: list[MeasurementRecord]


def _text(value: object) -> str | None:
    if not isinstance(value, str) or not value.strip():
        return None
    value.encode("utf-8")
    return value


_INT64 = range(-(2**63), 2**63)


def _integer(value: object) -> int | None:
    """An exact 64-bit integer, or None.

    OTLP JSON carries 64-bit integers as decimal text, so token counts and IDs
    can arrive as "123". Text and ints are parsed exactly, never through a float,
    which would merge two large IDs past 2**53 into one.
    """
    if isinstance(value, bool):
        return None
    if isinstance(value, str):
        try:
            value = int(value)
        except ValueError:
            return None
    elif isinstance(value, float):
        if not (isfinite(value) and value.is_integer()):
            return None
        value = int(value)
    return value if isinstance(value, int) and value in _INT64 else None


def _number(value: object) -> float | None:
    if isinstance(value, bool) or not isinstance(value, int | float):
        return None
    return float(value) if isfinite(value) else None


def _joined(value: object) -> str | None:
    if isinstance(value, list):
        return _text(",".join(item for item in value if isinstance(item, str) and item))
    return _text(value)


def _span_record(
    session_id: str, span: dict, span_id: str, origin: int | None, labels: dict, agent_labels: dict[str, str],
) -> SpanRecord:
    name = span.get("name", "")
    if not isinstance(name, str):
        raise TypeError("Analysis requires a string span name")
    name.encode("utf-8")
    timing = span_timing(span, origin)
    fields = span["_normalized"]
    return SpanRecord(
        session_id=session_id,
        span_id=span_id,
        parent_span_id=_text(span.get("parent_span_id_hex")),
        name=name,
        category=fields["category"],
        start_time=timing["start_time_unix_nano"],
        relative_time_ms=timing["relative_time_ms"],
        duration_ms=timing["duration_ms"],
        first_output_ms=timing["first_output_ms"],
        is_error=fields["is_error"],
        hidden=fields["hidden"],
        tool_name=_text(fields.get("tool_name")),
        provider=_text(fields.get("provider")),
        request_model=_text(fields.get("request_model")),
        response_model=_text(fields.get("response_model")),
        input_tokens=_integer(fields.get("input_tokens")),
        output_tokens=_integer(fields.get("output_tokens")),
        finish_reason=_joined(fields.get("finish_reasons")),
        interruption_source=_text(fields.get("interruption_source")),
        interruption_probability=_number(fields.get("interruption_probability")),
        **labels,
        labels=agent_labels,
    )


def _attribute_value(value: object) -> object:
    """Decode one OTLP attribute value, keeping its OpenTelemetry type.

    Protobuf JSON writes 64-bit integers as text, so "1" is a number only when it
    came from int_value; the same text in string_value stays text.
    """
    if not isinstance(value, dict):
        return None
    if "string_value" in value:
        return value["string_value"]
    if "bool_value" in value:
        return value["bool_value"]
    if "int_value" in value:
        return _integer(value["int_value"])
    if "double_value" in value:
        number = value["double_value"]
        if isinstance(number, bool) or not isinstance(number, int | float | str):
            return None
        try:
            # Protobuf JSON writes NaN and infinities as text; the rules refuse them.
            return float(number)
        except ValueError:
            return None
    return None


def _attributes(items: object) -> dict[str, object]:
    return {
        item["key"]: _attribute_value(item.get("value"))
        for item in (items if isinstance(items, list) else [])
        if isinstance(item, dict) and isinstance(item.get("key"), str)
    }


def _agreed(sources) -> dict[str, str]:
    """The labels every place that sets them agrees on; a key with two values is left out."""
    values: dict[str, set[str]] = {}
    for labels in sources:
        for key, value in labels.items():
            values.setdefault(key, set()).add(value)
    return {key: next(iter(found)) for key, found in values.items() if len(found) == 1}


@dataclass(frozen=True)
class _AgentLabels:
    """The agent's finchvox.label.<key> attributes in one trace, by scope.

    A step's labels come from its deployment (the resource), then the labels the
    call agrees on, then the step's own; the narrowest wins. A key set on two
    steps of the call with different values labels neither the call nor the
    other steps, only the steps that set it.
    """
    deployment: dict[str, dict[str, str]]
    own: dict[str, dict[str, str]]
    call: dict[str, str]
    dropped: int

    @classmethod
    def read(cls, spans: dict[str, dict]) -> "_AgentLabels":
        deployment, own, dropped = {}, {}, set()
        for span_id, span in spans.items():
            resource = span.get("resource")
            deployment[span_id], from_resource = label_rules.extract(
                _attributes(resource.get("attributes") if isinstance(resource, dict) else None),
            )
            own[span_id], from_span = label_rules.extract(_attributes(span.get("attributes")))
            # Program labels repeat on every step, so a bad one is counted once.
            dropped |= {("deployment", key) for key in from_resource} | {("step", key) for key in from_span}
        return cls(deployment, own, _agreed(own.values()), len(dropped))

    def for_span(self, span_id: str) -> dict[str, str]:
        return {**self.deployment.get(span_id, {}), **self.call, **self.own.get(span_id, {})}

    @property
    def trace(self) -> dict[str, str]:
        return {**_agreed(self.deployment.values()), **self.call}


def _measurement_rows(
    session_id: str, span: dict, span_id: str, labels: dict, agent_labels: dict[str, str],
) -> tuple[list[MeasurementRecord], int, int]:
    """The span's measurement events, with counts of skipped events and dropped labels."""
    rows, skipped, dropped = [], 0, 0
    events = span.get("events")
    for index, event in enumerate(events if isinstance(events, list) else []):
        if not isinstance(event, dict) or event.get("name") != measurements.EVENT_NAME:
            continue
        try:
            measurement = measurements.parse(_attributes(event.get("attributes")))
            observed_at = timestamp_nano(event.get("time_unix_nano"))
        except ValueError:
            measurement = None
        if measurement is None:
            skipped += 1
            continue
        dropped += len(measurement.dropped_labels)
        rows.append(MeasurementRecord(
            session_id=session_id,
            span_id=span_id,
            event_index=index,
            name=measurement.name,
            value=measurement.value,
            unit=measurement.unit,
            business_id=measurement.business_id,
            observed_at=observed_at,
            span_name=span["name"],
            tool_name=_text(span["_normalized"].get("tool_name")),
            labels={**agent_labels, **measurement.labels},
            **labels,
        ))
    return rows, skipped, dropped


def _stage_carriers(turns: list[dict]) -> dict[str, set[str]]:
    """Which turn spans keep each stage timing, so every delay is counted once.

    LiveKit records the transcript and end-of-turn delays on the caller's turn and
    copies them onto the agent turn that answers. As in replay's breakdown, a
    stage is kept on caller turns when any caller turn has it, otherwise on the
    agent turns that do.
    """
    carriers = {}
    for normalized_key, _ in TURN_STAGE_FIELDS.values():
        carrying = [turn for turn in turns if turn["_normalized"].get(normalized_key) is not None]
        callers = [turn for turn in carrying if turn.get("name") == "user_turn"]
        carriers[normalized_key] = {turn["span_id_hex"] for turn in callers or carrying}
    return carriers


def _by_span(measurements: list[ReplyMeasurement], turn_ids: set[str]):
    """Measurements keyed by their turn, and those that name no turn of this trace."""
    linked, unlinked = {}, []
    for measurement in measurements:
        if measurement.span_id in turn_ids and measurement.span_id not in linked:
            linked[measurement.span_id] = measurement
        else:
            unlinked.append(measurement)
    return linked, unlinked


def _turn_rows(
    session_id: str, unique: list[dict], metrics: Metrics, labels_by_id: dict, agent_labels: _AgentLabels,
) -> list[TurnRecord]:
    # Older LiveKit versions name the reply span "turn"; the adapter marks it as a reply, as the transcript uses.
    turns = sorted(
        (span for span in unique
         if (span.get("name") in _TURN_NAMES or span["_normalized"].get("is_reply"))
         and _text(span.get("span_id_hex"))),
        key=lambda span: (timestamp_nano(span.get("start_time_unix_nano")) or 0, span["span_id_hex"]),
    )
    turn_ids = {span["span_id_hex"] for span in turns}
    with_text = {message.span_ids[0] for message in Conversation(unique).get_messages() if message.span_ids}
    # Spans first, the report only for the whole series, exactly as replay counts them.
    measured, unlinked = _by_span(metrics.reply_measurements(), turn_ids)
    estimated, unlinked_estimates = _by_span(metrics.estimated_reply_measurements(), turn_ids)
    carriers = _stage_carriers(turns)

    rows = []
    caller_spoke = False
    for span in turns:
        span_id = span["span_id_hex"]
        caller = span.get("name") == "user_turn"
        has_text = span_id in with_text
        fields = span["_normalized"]
        measurement = measured.get(span_id)
        estimate = estimated.get(span_id)
        rows.append({
            "span_id": span_id,
            "role": "caller" if caller else "agent",
            "started_at": timestamp_nano(span.get("start_time_unix_nano")),
            "status": None if caller else agent_turn_status(span),
            "has_text": has_text,
            "after_caller_spoke": caller_spoke,
            "reply_latency_ms": measurement.latency_ms if measurement else None,
            "reply_latency_source": measurement.source if measurement else None,
            "estimated_reply_latency_ms": estimate.latency_ms if estimate else None,
            **{
                column: milliseconds(fields.get(key)) if span_id in carriers[key] else None
                for key, column in TURN_STAGE_FIELDS.values()
            },
            **labels_by_id.get(span_id, _UNKNOWN_LABELS),
            "labels": agent_labels.for_span(span_id),
        })
        caller_spoke = caller_spoke or (caller and has_text)

    # A timing the report could not pair with a turn is kept, not dropped.
    for measurement, estimate in [(item, None) for item in unlinked] + [(None, item) for item in unlinked_estimates]:
        timing = measurement or estimate
        rows.append({
            "span_id": None, "role": "agent", "started_at": timing.timestamp_nano, "status": None,
            "has_text": None, "after_caller_spoke": None,
            "reply_latency_ms": measurement.latency_ms if measurement else None,
            "reply_latency_source": measurement.source if measurement else None,
            "estimated_reply_latency_ms": estimate.latency_ms if estimate else None,
            **{column: None for _, column in TURN_STAGE_FIELDS.values()},
            **_UNKNOWN_LABELS,
            "labels": agent_labels.trace,
        })

    rows.sort(key=lambda row: (row["started_at"] is None, row["started_at"] or 0, row["span_id"] or ""))
    return [TurnRecord(session_id=session_id, turn_index=index, **row) for index, row in enumerate(rows)]


def build_analysis_records(
    session_id: str, spans: list[dict], report: dict | None
) -> AnalysisRecords | None:
    """Return LiveKit records, or None for a trace outside the analysis scope."""
    adapter = get_adapter(spans)
    if adapter.get_platform() != "livekit":
        return None

    unique = adapter.normalize_spans([span.copy() for span in unique_spans(spans)])
    origin, end = trace_bounds(unique)
    by_id = {span_id: span for span in unique if (span_id := _text(span.get("span_id_hex")))}
    agent_labels = _AgentLabels.read(by_id)
    span_rows, measurement_rows = [], []
    skipped, dropped = 0, agent_labels.dropped
    labels_by_id = {}
    for span_id, span in by_id.items():
        labels = {key: _text(value) for key, value in span_labels(span).items()}
        labels_by_id[span_id] = labels
        step_labels = agent_labels.for_span(span_id)
        span_rows.append(_span_record(session_id, span, span_id, origin, labels, step_labels))
        rows, span_skipped, span_dropped = _measurement_rows(session_id, span, span_id, labels, step_labels)
        measurement_rows += rows
        skipped += span_skipped
        dropped += span_dropped

    # The same inputs as replay's /metrics, so both report the same timings.
    messages = report_messages(report, Conversation(unique).to_dict_list()) if report else []
    metrics = Metrics(unique, report_messages=messages)
    trace = TraceRecord(
        session_id=session_id,
        start_time=origin,
        duration_ms=elapsed_ms(origin, end),
        **{key: _text(value) for key, value in session_labels(unique).items()},
        labels=agent_labels.trace,
        measurements_skipped=skipped,
        labels_dropped=dropped,
    )
    return AnalysisRecords(
        trace, _turn_rows(session_id, unique, metrics, labels_by_id, agent_labels), span_rows, measurement_rows,
    )
