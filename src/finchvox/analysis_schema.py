"""The one list of analysis columns.

Each stored analysis table is a dataclass whose fields carry their column's
meaning. The table definitions, the analysis catalog and the API's row types are
all generated from these classes, so a column is added in one place.

The tables live in their own `analysis` schema of the evidence database. They are
derived from the evidence, so a new layout drops the schema and rebuilds it.
"""

from collections.abc import Mapping
from dataclasses import dataclass, field, fields
from typing import Any

SCHEMA = "analysis"
# The SQL type stored for each catalog type. Timestamps are Unix nanoseconds.
_SQL_TYPES = {
    "string": "VARCHAR", "integer": "BIGINT", "number": "DOUBLE",
    "timestamp": "BIGINT", "boolean": "BOOLEAN", "labels": "MAP(VARCHAR, VARCHAR)",
}


@dataclass(frozen=True)
class AnalysisField:
    type: str
    description: str
    unit: str | None = None
    nullable: bool = False
    sortable: bool = False
    groupable: bool = False
    # False for values a query may use but rows never show, such as Finchvox's
    # random call ID, which differs between installs holding the same call.
    returned: bool = True
    # Only counted with count_distinct: never returned, filtered, compared or
    # grouped, so no question can test whether one value exists.
    distinct_only: bool = False

    @property
    def operators(self) -> list[str]:
        if self.type in ("url", "labels") or self.distinct_only:
            return []
        operators = ["eq", "ne"]
        if self.type in ("integer", "number", "timestamp"):
            operators.extend(("gt", "gte", "lt", "lte"))
        if self.nullable:
            operators.extend(("is_null", "not_null"))
        return operators


def column(
    type: str, description: str, unit: str | None = None, *, nullable: bool = False,
    sortable: bool = False, groupable: bool = False, distinct_only: bool = False,
) -> Any:
    spec = AnalysisField(
        type, description, unit, nullable, sortable, groupable,
        returned=not distinct_only, distinct_only=distinct_only,
    )
    return field(metadata={"analysis": spec})


def _session_id() -> Any:
    return column("string", "Saved Finchvox replay ID of the trace this row came from.")


def _labels(scope: str) -> tuple[Any, Any, Any]:
    return (
        column("string", f"OpenTelemetry service.name {scope}.", nullable=True, groupable=True),
        column("string", f"OpenTelemetry service.version {scope}.", nullable=True, groupable=True),
        column("string", f"LiveKit lk.deployment_id {scope}.", nullable=True, groupable=True),
    )


def _agent_labels(scope: str) -> Any:
    return column(
        "labels",
        f"The agent's own labels {scope}: finchvox.label.<key> attributes set for the deployment, the program, "
        "the call or the step, the narrowest winning. Filter, group or count by one as labels.<key>, for "
        "example labels.prompt_version.",
    )


def _stage(description: str) -> Any:
    return column("number", f"{description} Stored once per turn; null when not recorded.", "ms",
                  nullable=True, sortable=True)


_TRACE_LABELS = _labels("on the agent_session span, or from unambiguous labels for a service in a partial trace")
_TURN_LABELS = _labels("on this turn's span (null for a reply timing not linked to a turn)")
_SPAN_LABELS = _labels("on this span")


@dataclass(frozen=True)
class TraceRecord:
    """One saved trace. Calls are built from these when a query runs."""
    session_id: str = _session_id()
    start_time: int | None = column("timestamp", "Earliest recorded span start.", "UTC", nullable=True)
    duration_ms: float | None = column(
        "number", "Elapsed time from the earliest span start to the latest span end.", "ms", nullable=True,
    )
    service_name: str | None = _TRACE_LABELS[0]
    service_version: str | None = _TRACE_LABELS[1]
    deployment_id: str | None = _TRACE_LABELS[2]
    labels: Mapping[str, str] = _agent_labels("that hold for the whole trace")
    measurements_skipped: int = column(
        "integer", "finchvox.measurement events skipped because they broke the event rules.",
    )
    labels_dropped: int = column(
        "integer",
        "Labels dropped from the trace's steps and events: a bad key, more than 8 in one place, or a value "
        "that isn't short text, a whole number or true/false.",
    )


@dataclass(frozen=True)
class TurnRecord:
    session_id: str = _session_id()
    turn_index: int = column("integer", "Position in time order within the trace.")
    span_id: str | None = column(
        "string", "The saved user_turn or agent_turn span. Null for a reply timing not linked to a turn.",
        nullable=True,
    )
    role: str = column("string", "caller or agent.", groupable=True)
    started_at: int | None = column(
        "timestamp", "Turn span start, or the report message time for an unlinked timing.",
        "UTC", nullable=True, sortable=True,
    )
    status: str | None = column(
        "string",
        "For agent turns, what the caller heard: spoken, partly_played (cut off while playing) or "
        "abandoned (a draft dropped before it played). Null for caller turns.",
        nullable=True, groupable=True,
    )
    has_text: bool | None = column(
        "boolean", "The turn produced transcript text. Null for an unlinked timing.",
        nullable=True, groupable=True,
    )
    after_caller_spoke: bool | None = column(
        "boolean",
        "The turn started after the caller's first turn with text. Spoken agent turns with this set are "
        "the replies the caller heard; the greeting is not one.",
        nullable=True, groupable=True,
    )
    reply_latency_ms: float | None = column(
        "number",
        "LiveKit's end-to-end reply timing for this agent turn. Null when LiveKit did not time it, which "
        "happens when a reply restarted because the caller kept talking. A cut-off reply can be timed.",
        "ms", nullable=True, sortable=True,
    )
    reply_latency_source: str | None = column(
        "string",
        "span (recorded on the turn span) or livekit_session_report (the report, used for the whole trace "
        "when no span carried timings). Null without a timing.",
        nullable=True, groupable=True,
    )
    estimated_reply_latency_ms: float | None = column(
        "number",
        "For a reply LiveKit did not time: agent speech start minus the caller's last speech stop since the "
        "previous reply, both from the session report. An estimate, not a measurement.",
        "ms", nullable=True, sortable=True,
    )
    transcription_delay_ms: float | None = _stage("Wait for the final transcript after the caller stopped speaking.")
    end_of_turn_delay_ms: float | None = _stage(
        "End-of-turn decision after the caller stopped speaking; includes the transcript wait.",
    )
    turn_hook_ms: float | None = _stage("Time in the agent's on_user_turn_completed hook.")
    queue_wait_ms: float | None = _stage("Time the reply waited in the speech queue.")
    service_name: str | None = _TURN_LABELS[0]
    service_version: str | None = _TURN_LABELS[1]
    deployment_id: str | None = _TURN_LABELS[2]
    labels: Mapping[str, str] = _agent_labels("for this turn")


@dataclass(frozen=True)
class SpanRecord:
    session_id: str = _session_id()
    span_id: str = column("string", "Saved OpenTelemetry span ID within the session.")
    parent_span_id: str | None = column("string", "Recorded parent span ID, if supplied.", nullable=True)
    name: str = column("string", "Original span name, such as llm_request or function_tool.", groupable=True)
    category: str = column("string", "Finchvox category, such as llm, tts, or tool.", groupable=True)
    start_time: int | None = column("timestamp", "Recorded span start.", "UTC", nullable=True, sortable=True)
    relative_time_ms: float | None = column("number", "Time since the first saved span.", "ms", nullable=True)
    duration_ms: float | None = column("number", "Recorded span duration.", "ms", nullable=True, sortable=True)
    first_output_ms: float | None = column(
        "number", "Recorded wait for first LLM or TTS output, when available.",
        "ms", nullable=True, sortable=True,
    )
    is_error: bool = column("boolean", "True if the saved span is marked as an error.", groupable=True)
    hidden: bool = column("boolean", "Hidden in replay by default (usually a wrapper).")
    tool_name: str | None = column("string", "Recorded function name, if supplied.", nullable=True, groupable=True)
    provider: str | None = column(
        "string", "gen_ai.provider.name, such as openai.", nullable=True, groupable=True,
    )
    request_model: str | None = column(
        "string", "gen_ai.request.model: the model the agent asked for.", nullable=True, groupable=True,
    )
    response_model: str | None = column(
        "string", "gen_ai.response.model: the model the provider says answered.", nullable=True, groupable=True,
    )
    input_tokens: int | None = column(
        "integer", "gen_ai.usage.input_tokens reported for this request.", nullable=True, sortable=True,
    )
    output_tokens: int | None = column(
        "integer", "gen_ai.usage.output_tokens reported for this request.", nullable=True, sortable=True,
    )
    finish_reason: str | None = column(
        "string", "gen_ai.response.finish_reasons, joined with commas.", nullable=True, groupable=True,
    )
    interruption_source: str | None = column(
        "string", "lk.interruption.source: what LiveKit says interrupted the agent.", nullable=True, groupable=True,
    )
    interruption_probability: float | None = column(
        "number", "lk.interruption.probability from LiveKit's interruption detector.", nullable=True,
    )
    service_name: str | None = _SPAN_LABELS[0]
    service_version: str | None = _SPAN_LABELS[1]
    deployment_id: str | None = _SPAN_LABELS[2]
    labels: Mapping[str, str] = _agent_labels("for this step")


_MEASUREMENT_LABELS = _labels("on the span that recorded the measurement")


@dataclass(frozen=True)
class MeasurementRecord:
    """One finchvox.measurement span event the agent added."""
    session_id: str = _session_id()
    span_id: str = column("string", "The span the agent's code was running in when it recorded the measurement.")
    event_index: int = column("integer", "Position of the event among that span's events.")
    name: str = column("string", "The measurement's name, such as booking_confirmed.", groupable=True)
    value: float = column("number", "The value the agent recorded.", sortable=True)
    unit: str | None = column("string", "The unit the agent gave, if any.", nullable=True, groupable=True)
    business_id: str | None = column(
        "string",
        "The agent's own ID for the thing measured, such as an order number, so a retry is counted once. Only "
        "count_distinct can use it; it is never returned, filtered or grouped.",
        nullable=True, distinct_only=True,
    )
    observed_at: int | None = column("timestamp", "When the agent recorded it.", "UTC", nullable=True, sortable=True)
    span_name: str = column(
        "string", "Name of the recording span, such as function_tool or on_session_end.", groupable=True,
    )
    tool_name: str | None = column(
        "string", "The tool, when a tool call recorded it.", nullable=True, groupable=True,
    )
    labels: Mapping[str, str] = _agent_labels(
        "for this measurement, the event's own labels (such as branch) winning over its step's and call's",
    )
    service_name: str | None = _MEASUREMENT_LABELS[0]
    service_version: str | None = _MEASUREMENT_LABELS[1]
    deployment_id: str | None = _MEASUREMENT_LABELS[2]


@dataclass(frozen=True)
class Table:
    name: str
    record: type
    key: tuple[str, ...]

    @property
    def columns(self) -> tuple[str, ...]:
        return tuple(item.name for item in fields(self.record))

    @property
    def qualified(self) -> str:
        return f"{SCHEMA}.{self.name}"

    def ddl(self) -> str:
        columns = ", ".join(
            f"{item.name} {_SQL_TYPES[item.metadata['analysis'].type]}" for item in fields(self.record)
        )
        return f"CREATE TABLE IF NOT EXISTS {self.qualified} ({columns}, PRIMARY KEY ({', '.join(self.key)}))"


TABLES = (
    Table("traces", TraceRecord, ("session_id",)),
    Table("turns", TurnRecord, ("session_id", "turn_index")),
    Table("spans", SpanRecord, ("session_id", "span_id")),
    Table("measurements", MeasurementRecord, ("session_id", "span_id", "event_index")),
)

# Each row's call, and the call's start: the earliest start among its traces.
# Every dataset's time window uses that start, so a call and all of its rows
# fall in the same window.
_CALL_STARTS = f"""
    SELECT c.session_id, c.call_id, min(t.start_time) OVER (PARTITION BY c.call_id) AS call_start
    FROM call_traces AS c JOIN {SCHEMA}.traces AS t USING (session_id)
"""


@dataclass(frozen=True)
class Dataset:
    row_unit: str
    window_field: str
    ids: tuple[str, ...]
    source: str
    fields: dict[str, AnalysisField]


def _record_fields(record: type) -> dict[str, AnalysisField]:
    return {item.name: item.metadata["analysis"] for item in fields(record)}


_TRACE_URL = AnalysisField("url", "Relative URL that opens the exact cited span in Finchvox.", nullable=True)
_CALL_ID = AnalysisField(
    "string", "Finchvox call ID, for counting calls; not returned, since it differs between installs.",
    returned=False, distinct_only=True,
)
_CALL_START = AnalysisField(
    "timestamp", "Start of this row's call: the earliest start among its traces. Queries window on it.",
    "UTC", nullable=True, sortable=True,
)


def _with_call(table: str) -> str:
    return f"SELECT d.*, s.call_id, s.call_start FROM {SCHEMA}.{table} AS d JOIN ({_CALL_STARTS}) AS s USING (session_id)"


DATASETS = {
    "calls": Dataset(
        "call: its conversation trace and any related trace, such as LiveKit's separate shutdown trace",
        "start_time", ("call_id",),
        f"""
        SELECT c.call_id,
            coalesce(max(t.session_id) FILTER (WHERE c.conversation), min(t.session_id)) AS session_id,
            min(t.start_time) AS start_time,
            coalesce(max(t.duration_ms) FILTER (WHERE c.conversation), max(t.duration_ms)) AS duration_ms,
            coalesce(max(t.service_name) FILTER (WHERE c.conversation), max(t.service_name)) AS service_name,
            coalesce(max(t.service_version) FILTER (WHERE c.conversation), max(t.service_version))
                AS service_version,
            coalesce(max(t.deployment_id) FILTER (WHERE c.conversation), max(t.deployment_id)) AS deployment_id,
            first(t.labels ORDER BY c.conversation DESC, t.session_id) AS labels,
            count(*) AS trace_count
        FROM call_traces AS c JOIN {SCHEMA}.traces AS t USING (session_id)
        GROUP BY c.call_id
        """,
        {
            "call_id": _CALL_ID,
            "session_id": AnalysisField("string", "Replay ID of the call's conversation trace."),
            "start_time": AnalysisField(
                "timestamp", "Earliest start among the call's traces.", "UTC", nullable=True, sortable=True,
            ),
            "duration_ms": AnalysisField(
                "number", "Duration of the conversation trace, so a late shutdown trace does not lengthen it.",
                "ms", nullable=True, sortable=True,
            ),
            **{
                name: AnalysisField("string", f"{label} of the call's conversation trace.", nullable=True, groupable=True)
                for name, label in (
                    ("service_name", "OpenTelemetry service.name"),
                    ("service_version", "OpenTelemetry service.version"),
                    ("deployment_id", "LiveKit lk.deployment_id"),
                )
            },
            "labels": AnalysisField(
                "labels",
                "The agent's own labels that hold for the call's conversation trace: finchvox.label.<key> "
                "attributes set for the deployment, the program or the call. Group by one as labels.<key>.",
            ),
            "trace_count": AnalysisField("integer", "Saved traces in the call.", sortable=True),
            "session_url": AnalysisField("url", "Relative URL for opening the call in Finchvox."),
        },
    ),
    "turns": Dataset(
        "caller or agent turn, or a reply timing LiveKit could not link to a turn",
        "call_start", ("session_id", "turn_index"), _with_call("turns"),
        {**_record_fields(TurnRecord), "call_id": _CALL_ID, "call_start": _CALL_START, "trace_url": _TRACE_URL},
    ),
    "spans": Dataset(
        "saved span", "call_start", ("session_id", "span_id"), _with_call("spans"),
        {**_record_fields(SpanRecord), "call_id": _CALL_ID, "call_start": _CALL_START,
         "trace_url": AnalysisField("url", _TRACE_URL.description)},
    ),
    "measurements": Dataset(
        "finchvox.measurement event the agent recorded on a span; it counts in the window its call started in",
        "call_start", ("session_id", "span_id", "event_index"), _with_call("measurements"),
        {**_record_fields(MeasurementRecord), "call_id": _CALL_ID, "call_start": _CALL_START,
         "trace_url": AnalysisField("url", "Relative URL that opens the recording span in Finchvox.")},
    ),
}
