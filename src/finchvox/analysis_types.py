"""JSON requests, responses, and limits for the saved-session analysis API."""

import re
from datetime import UTC, datetime, timedelta
from typing import Annotated, Literal, NotRequired, Protocol

from pydantic import BaseModel, ConfigDict, Field, model_validator
from typing_extensions import TypedDict

from finchvox.analysis_schema import DATASETS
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

DatasetName = Literal["calls", "turns", "spans", "measurements"]
FilterOperator = Literal["eq", "ne", "gt", "gte", "lt", "lte", "is_null", "not_null"]
Cursor = Annotated[str, Field(pattern=CURSOR_PATTERN)]
Timestamp = Annotated[str, Field(pattern=f"^{_TIMESTAMP.pattern}$", max_length=35)]


class AnalysisUnavailable(Exception):
    """Saved evidence is temporarily unavailable for analysis."""


class IndexChanged(Exception):
    """The evidence revision no longer matches the cursor."""


class QueryTooSlow(Exception):
    """A question ran past the per-query time limit and was stopped."""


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
    field: str = Field(max_length=64, description="A row field, or with metrics, a metric name.")
    direction: Literal["asc", "desc"] = "desc"


MetricFunction = Literal[
    "count", "count_distinct", "sum", "avg", "min", "max", "p50", "p90", "p95", "p99",
    "share", "slowest", "fastest",
]
MAX_METRICS = 8
MAX_EXAMPLES = 5
# Grouping by one call or trace makes a group per call, so it needs a ranking and a short page.
MAX_TOP_GROUPS = 50
_METRIC_NAME = r"^[a-z][a-z0-9_]{0,63}$"


class Metric(_Request):
    """One calculation over the rows that match the filters, per group."""

    function: MetricFunction
    field: str | None = Field(default=None, max_length=64)
    op: FilterOperator | None = Field(default=None, description="For share: the condition a row must meet.")
    value: str | bool | int | float | None = None
    n: int = Field(default=3, ge=1, le=MAX_EXAMPLES, description="For slowest and fastest: examples per group.")
    name: str | None = Field(default=None, pattern=_METRIC_NAME, description="The result's key.")

    @property
    def key(self) -> str:
        return self.name or (self.function if self.field is None else f"{self.function}_{self.field}")

    @model_validator(mode="after")
    def _validate_arguments(self):
        if self.field is None and self.function != "count":
            raise ValueError(f"{self.function} needs a field")
        if (self.op is None) != (self.function != "share"):
            raise ValueError("share needs op (and value), and only share takes them")
        if self.op is None and self.value is not None:
            raise ValueError("value is only for share")
        if not re.fullmatch(_METRIC_NAME, self.key):
            raise ValueError(f"Set name for the metric on {self.field}")
        return self


class QueryRequest(_Request):
    dataset: DatasetName
    from_time: Timestamp = Field(alias="from", description="Inclusive start of the time window.")
    to_time: Timestamp = Field(alias="to", description="Exclusive end of the time window.")
    filters: list[Comparison] = Field(default_factory=list, max_length=12)
    metrics: list[Metric] = Field(
        default_factory=list, max_length=MAX_METRICS,
        description="Without metrics the query returns rows; with metrics, one group per group_by value.",
    )
    group_by: list[Annotated[str, Field(max_length=64)]] = Field(default_factory=list, max_length=2)
    totals: bool = Field(default=False, description="Also compute every metric over all groups together.")
    sort: Sort | None = None
    limit: int = Field(default=50, ge=1, le=MAX_PAGE_SIZE)
    cursor: Cursor | None = None

    @model_validator(mode="after")
    def _validate_window_and_shape(self):
        difference = parse_timestamp(self.to_time) - parse_timestamp(self.from_time)
        if not 0 < difference <= MAX_WINDOW_DAYS * _DAY_NANO:
            raise ValueError(f"Use a nonempty time window of at most {MAX_WINDOW_DAYS} days")
        if self.group_by and not self.metrics:
            raise ValueError("group_by needs metrics, for example [{\"function\": \"count\"}]")
        if self.totals and not self.group_by:
            raise ValueError("totals needs group_by; without it the one group is the total")
        if self.sort and self.metrics and not self.group_by:
            raise ValueError("With metrics, sort orders the groups, so it needs group_by")
        if len(set(self.group_by)) != len(self.group_by):
            raise ValueError("group_by fields must be distinct")
        keys = [metric.key for metric in self.metrics]
        if len(set(keys)) != len(keys):
            raise ValueError("Each metric needs a distinct name; set name on repeated ones")
        return self


# The JSON type of each catalog type in an API row: timestamps are RFC 3339 text.
_ROW_TYPES = {
    "string": str, "integer": int, "number": float, "timestamp": str, "boolean": bool, "url": str,
    "labels": dict[str, str],
}


def _row_type(name: str, dataset: DatasetName) -> type:
    """A dataset's API row, generated from the one analysis column list."""
    return TypedDict(name, {
        key: _ROW_TYPES[spec.type] | None if spec.nullable else _ROW_TYPES[spec.type]
        for key, spec in DATASETS[dataset].fields.items() if spec.returned
    })


CallRow = _row_type("CallRow", "calls")
TurnRow = _row_type("TurnRow", "turns")
SpanRow = _row_type("SpanRow", "spans")
MeasurementRow = _row_type("MeasurementRow", "measurements")


class IndexReady(TypedDict):
    ready: Literal[True]
    revision: str
    reconciled_at: str
    traces_without_start_time: int
    turns_without_start_time: int
    spans_without_start_time: int
    measurements_skipped: int
    labels_dropped: int


class IndexLoading(TypedDict):
    ready: Literal[False]


class FieldInfo(TypedDict):
    type: Literal["string", "integer", "number", "timestamp", "boolean", "url", "labels"]
    description: str
    unit: str | None
    nullable: bool
    sortable: bool
    groupable: bool
    returned: bool
    distinct_only: bool
    operators: list[FilterOperator]
    functions: list[MetricFunction]


class DatasetInfo(TypedDict):
    row_unit: str
    window_field: str
    fields: dict[str, FieldInfo]


class Limits(TypedDict):
    page_size: int
    window_days: int
    metrics: int
    examples_per_group: int
    top_groups: int
    query_seconds: float


class Catalog(TypedDict):
    version: Literal[3]
    platform: Literal["livekit"]
    index: IndexReady | IndexLoading
    limits: Limits
    datasets: dict[DatasetName, DatasetInfo]
    examples: dict[str, dict]
    workflows: dict[str, str]


class Share(TypedDict):
    share: float | None
    matching: int
    of: int


class AggregateValue(TypedDict):
    value: int | float | str | None
    measured: int
    of: int


class Example(TypedDict):
    session_id: str
    span_id: NotRequired[str | None]
    value: float | int | str | None
    url: str | None


class GroupCoverage(TypedDict):
    calls_with_rows: int
    calls_active: NotRequired[int | None]


class Group(TypedDict):
    values: dict[str, str | bool | int | float | None]
    row_count: int
    metrics: dict[str, int | Share | AggregateValue | list[Example]]
    coverage: GroupCoverage
    warnings: list[str]


class Coverage(TypedDict):
    calls_active: int
    calls_with_rows: int


class Page(TypedDict):
    total_count: int
    next_cursor: str | None
    index: IndexReady


Period = TypedDict("Period", {"from": str, "to": str})


class QueryResult(Page):
    dataset: DatasetName
    row_unit: str
    period: Period
    rows: NotRequired[list[CallRow | TurnRow | SpanRow | MeasurementRow]]
    groups: NotRequired[list[Group]]
    totals: NotRequired[Group]
    coverage: NotRequired[Coverage]


class SpanPage(Page):
    session_id: str
    spans: list[SpanRow]


class TurnTimings(TypedDict):
    reply_latency_ms: float | None
    reply_latency_source: str | None
    estimated_reply_latency_ms: float | None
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
    def catalog(self, dataset: DatasetName | None = None) -> Catalog: ...

    def query(self, request: QueryRequest, *, scope: str = "") -> QueryResult: ...

    def list_spans(self, session_id: str, limit: int, cursor: str | None, *, scope: str = "") -> SpanPage | None: ...

    def get_span(self, session_id: str, span_id: str) -> SpanDetail | None: ...
