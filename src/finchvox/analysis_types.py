"""JSON requests, responses, and limits for the saved-session analysis API."""

import re
from datetime import UTC, datetime, timedelta
from typing import Annotated, Literal, NotRequired, Protocol

from pydantic import BaseModel, ConfigDict, Field, model_validator
from typing_extensions import TypedDict

from finchvox.trace_fields import MAX_TIMESTAMP

API_PREFIX = "/api/v1"
MAX_PAGE_SIZE = 200
MAX_WINDOW_DAYS = 31
CURSOR_PATTERN = r"^[0-9a-f]{32}\.[0-9a-f]{32}\.[1-9][0-9]{0,9}$"
_DAY_NANO = 86_400_000_000_000
_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)
_TIMESTAMP = re.compile(
    r"(\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2})(?:\.(\d{1,9}))?(Z|[+-](?:[01]\d|2[0-3]):[0-5]\d)"
)

DatasetName = Literal["sessions", "replies", "spans"]
FilterOperator = Literal["eq", "ne", "gt", "gte", "lt", "lte", "is_null", "not_null"]
Cursor = Annotated[str, Field(pattern=CURSOR_PATTERN)]
ReplySource = Literal["span", "livekit_session_report", "estimate"]
Timestamp = Annotated[str, Field(pattern=f"^{_TIMESTAMP.pattern}$", max_length=35)]


class AnalysisUnavailable(Exception):
    """Saved evidence is temporarily unavailable for analysis."""


class IndexChanged(Exception):
    """The evidence revision no longer matches the cursor."""


def parse_timestamp(text: str) -> int:
    match = _TIMESTAMP.fullmatch(text)
    if not match:
        raise ValueError("Use an RFC 3339 timestamp with an explicit timezone")
    whole, fraction, zone = match.groups()
    parsed = datetime.fromisoformat(whole + zone)
    delta = parsed - _EPOCH
    nano = delta.days * _DAY_NANO + delta.seconds * 1_000_000_000
    nano += int((fraction or "").ljust(9, "0"))
    if not 0 <= nano <= MAX_TIMESTAMP:
        raise ValueError("Timestamp is outside the supported Unix nanosecond range")
    return nano


def format_timestamp(nano: int | None) -> str | None:
    if nano is None:
        return None
    seconds, fraction = divmod(nano, 1_000_000_000)
    whole = (_EPOCH + timedelta(seconds=seconds)).strftime("%Y-%m-%dT%H:%M:%S")
    suffix = f".{fraction:09d}".rstrip("0") if fraction else ""
    return f"{whole}{suffix}Z"


class _Request(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class Comparison(_Request):
    field: str = Field(max_length=64)
    op: FilterOperator
    value: str | bool | int | float | None = None


class Sort(_Request):
    field: str = Field(max_length=64)
    direction: Literal["asc", "desc"] = "desc"


class QueryRequest(_Request):
    dataset: DatasetName
    from_time: Timestamp = Field(alias="from", description="Inclusive start of the time window.")
    to_time: Timestamp = Field(alias="to", description="Exclusive end of the time window.")
    filters: list[Comparison] = Field(default_factory=list, max_length=12)
    sort: Sort | None = None
    mode: Literal["rows", "count"] = "rows"
    group_by: list[Annotated[str, Field(max_length=64)]] = Field(default_factory=list, max_length=2)
    limit: int = Field(default=50, ge=1, le=MAX_PAGE_SIZE)
    cursor: Cursor | None = None

    @model_validator(mode="after")
    def _validate_window_and_mode(self):
        difference = parse_timestamp(self.to_time) - parse_timestamp(self.from_time)
        if not 0 < difference <= MAX_WINDOW_DAYS * _DAY_NANO:
            raise ValueError(f"Use a nonempty time window of at most {MAX_WINDOW_DAYS} days")
        if self.mode == "rows" and self.group_by:
            raise ValueError("group_by requires mode=count")
        if self.mode == "count" and self.sort:
            raise ValueError("sort requires mode=rows")
        if len(set(self.group_by)) != len(self.group_by):
            raise ValueError("group_by fields must be distinct")
        return self


class Labels(TypedDict):
    service_name: str | None
    service_version: str | None
    deployment_id: str | None


class SessionRow(Labels):
    session_id: str
    start_time: str | None
    duration_ms: float | None
    agent_turn_count: int
    measured_reply_count: int
    reply_timing_source: Literal["span", "livekit_session_report"] | None
    max_reply_latency_ms: float | None
    max_reply_span_id: str | None
    tool_error_count: int
    heard_reply_count: int | None
    timed_reply_count: int | None
    estimated_reply_count: int
    max_estimated_reply_latency_ms: float | None
    max_estimated_reply_span_id: str | None
    session_url: str
    max_reply_trace_url: str | None
    max_estimated_reply_trace_url: str | None


class ReplyRow(Labels):
    session_id: str
    reply_index: int
    measured_at: str | None
    reply_latency_ms: float
    source: ReplySource
    span_id: str | None
    trace_url: str | None


class SpanRow(Labels):
    session_id: str
    span_id: str
    parent_span_id: str | None
    name: str
    category: str
    start_time: str | None
    relative_time_ms: float | None
    duration_ms: float | None
    first_output_ms: float | None
    is_error: bool
    hidden: bool
    tool_name: str | None
    trace_url: str


class IndexReady(TypedDict):
    ready: Literal[True]
    revision: str
    reconciled_at: str
    sessions_without_start_time: int
    replies_without_measured_at: int
    spans_without_start_time: int


class IndexLoading(TypedDict):
    ready: Literal[False]


class FieldInfo(TypedDict):
    type: Literal["string", "integer", "number", "timestamp", "boolean", "url"]
    description: str
    unit: str | None
    nullable: bool
    sortable: bool
    groupable: bool
    operators: list[FilterOperator]


class DatasetInfo(TypedDict):
    row_unit: str
    window_field: str
    fields: dict[str, FieldInfo]


class Limits(TypedDict):
    page_size: int
    window_days: int


class Catalog(TypedDict):
    version: Literal[1]
    platform: Literal["livekit"]
    index: IndexReady | IndexLoading
    limits: Limits
    datasets: dict[DatasetName, DatasetInfo]
    examples: dict[str, dict]
    workflows: dict[str, str]


class Group(TypedDict):
    values: dict[str, str | bool | None]
    count: int


class Page(TypedDict):
    total_count: int
    next_cursor: str | None
    index: IndexReady


class QueryResult(Page):
    dataset: DatasetName
    row_unit: str
    rows: NotRequired[list[SessionRow | ReplyRow | SpanRow]]
    groups: NotRequired[list[Group]]


class SpanPage(Page):
    session_id: str
    spans: list[SpanRow]


class TurnTimings(TypedDict):
    reply_latency_ms: float | None
    transcription_delay_ms: float | None
    end_of_turn_delay_ms: float | None
    turn_hook_ms: float | None
    queue_wait_ms: float | None


class TurnEvidence(TypedDict):
    timings: TurnTimings
    step_count: int
    steps: list[SpanRow]


class SpanDetail(TypedDict):
    span: SpanRow
    turn: TurnEvidence | None
    index: IndexReady


class AnalysisReader(Protocol):
    def catalog(self) -> Catalog: ...

    def query(self, request: QueryRequest, *, scope: str = "") -> QueryResult: ...

    def list_spans(self, session_id: str, limit: int, cursor: str | None, *, scope: str = "") -> SpanPage | None: ...

    def get_span(self, session_id: str, span_id: str) -> SpanDetail | None: ...
