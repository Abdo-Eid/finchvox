"""Saved-session query semantics shared by SQL readers.

A question either returns rows or, with metrics, one group per group_by value.
Every field and function name in the SQL comes from the catalog below; every
client value is a bound parameter; metric results use positional aliases.
"""

import hashlib
import re
from collections.abc import Iterator
from contextlib import AbstractContextManager, contextmanager
from dataclasses import asdict
from difflib import get_close_matches
from math import isfinite
from typing import Protocol

import duckdb

from finchvox.analysis_schema import DATASETS, SCHEMA, AnalysisField, Dataset
from finchvox.analysis_types import (
    MAX_EXAMPLES,
    MAX_METRICS,
    MAX_PAGE_SIZE,
    MAX_TOP_GROUPS,
    MAX_WINDOW_DAYS,
    AnalysisUnavailable,
    Catalog,
    Comparison,
    DatasetName,
    IndexChanged,
    Metric,
    QueryRequest,
    QueryResult,
    QueryTooSlow,
    SpanDetail,
    SpanPage,
    format_timestamp,
    parse_timestamp,
)
from finchvox.labels import KEY_PATTERN as LABEL_KEY_PATTERN
from finchvox.trace_fields import (
    MAX_TIMESTAMP,
    TURN_STAGE_FIELDS,
    session_url,
    span_trace_url,
)

MAX_TURN_STEPS = 50
# Each question runs on its own reader connection with this limit, so a heavy one
# is stopped instead of slowing the uploads that write to the same database.
QUERY_TIME_LIMIT_MS = 10_000
_COMPARISONS = {"eq": "=", "ne": "!=", "gt": ">", "gte": ">=", "lt": "<", "lte": "<="}
_NULL_OPERATORS = {"is_null": "IS NULL", "not_null": "IS NOT NULL"}
# quantile_disc returns an actual value, so a percentile is a reply that can be opened.
_PERCENTILES = {"p50": 0.5, "p90": 0.9, "p95": 0.95, "p99": 0.99}
_MEASURED_FUNCTIONS = {"sum", "avg", "min", "max", *_PERCENTILES}
_MIN_SAMPLE = 20
_DISTINCT_FIELDS = {"session_id"}
# One agent label, named labels.<key>. The key passed the event rules when it
# was stored and passes this pattern here; it is still bound, never written into SQL.
_LABEL = re.compile(rf"labels\.({LABEL_KEY_PATTERN})")
_LABEL_FIELD = AnalysisField(
    "string", "One of the agent's labels; null on rows without it.", nullable=True, groupable=True,
)
# One group per call or trace: allowed only as a ranked, short list.
_PER_CALL_GROUPS = {"session_id"}
_CALL_LABELS = {"service_name", "service_version", "deployment_id"}
_TURN_TIMINGS = (
    "reply_latency_ms", "reply_latency_source", "estimated_reply_latency_ms",
    *(column for _, column in TURN_STAGE_FIELDS.values()),
)
_WINDOW = {"from": "2026-12-08T09:00:00Z", "to": "2026-12-08T10:00:00Z"}
# Replies the caller heard in full after first speaking, as replay counts them.
_HEARD_REPLIES = [
    {"field": "role", "op": "eq", "value": "agent"},
    {"field": "status", "op": "eq", "value": "spoken"},
    {"field": "has_text", "op": "eq", "value": True},
    {"field": "after_caller_spoke", "op": "eq", "value": True},
]
_OVER_3S = {"function": "share", "field": "reply_latency_ms", "op": "gt", "value": 3000, "name": "over_3s"}


class AnalysisSource(Protocol):
    def read(self) -> AbstractContextManager: ...


def _named_rows(cursor) -> list[dict]:
    names = [column[0] for column in cursor.description]
    return [dict(zip(names, row, strict=True)) for row in cursor.fetchall()]


@contextmanager
def _reading(index: AnalysisSource) -> Iterator:
    with index.read() as db:
        db.execute(f"SET SESSION max_execution_time = {int(QUERY_TIME_LIMIT_MS)}")
        try:
            yield db
        except duckdb.InterruptException as error:
            raise QueryTooSlow from error


def _functions(name: str, field: AnalysisField) -> list[str]:
    if field.type in ("url", "labels"):
        return []
    if field.distinct_only:
        return ["count_distinct"]
    functions = ["count", "share"]
    if name in _DISTINCT_FIELDS:
        functions.append("count_distinct")
    if field.type in ("integer", "number"):
        functions += ["sum", "avg", "min", "max", *_PERCENTILES, "slowest", "fastest"]
    elif field.type == "timestamp":
        functions += ["min", "max"]
    return functions


_EXAMPLES = {
    "calls": {"dataset": "calls", **_WINDOW, "limit": MAX_PAGE_SIZE},
    "reply_time_by_release": {
        "dataset": "turns", **_WINDOW, "filters": _HEARD_REPLIES,
        "group_by": ["service_version"], "totals": True,
        "metrics": [
            {"function": "count", "name": "heard_replies"},
            {"function": "share", "field": "reply_latency_ms", "op": "not_null", "name": "timed"},
            {"function": "p95", "field": "reply_latency_ms"},
            _OVER_3S,
            {"function": "slowest", "field": "reply_latency_ms"},
        ],
    },
    "untimed_replies": {
        "dataset": "turns", **_WINDOW,
        "filters": [*_HEARD_REPLIES, {"field": "reply_latency_ms", "op": "is_null"}],
        "metrics": [
            {"function": "count"},
            {"function": "max", "field": "estimated_reply_latency_ms"},
            {"function": "slowest", "field": "estimated_reply_latency_ms"},
        ],
    },
    "calls_with_most_slow_replies": {
        "dataset": "turns", **_WINDOW, "filters": _HEARD_REPLIES, "group_by": ["session_id"],
        "metrics": [_OVER_3S, {"function": "count", "name": "heard_replies"}],
        "sort": {"field": "over_3s"}, "limit": 10,
    },
    "slow_replies": {
        "dataset": "turns", **_WINDOW, "sort": {"field": "reply_latency_ms", "direction": "desc"},
        "filters": [{"field": "reply_latency_ms", "op": "gt", "value": 3000}],
    },
    "tool_outcomes_by_name": {
        "dataset": "spans", **_WINDOW, "filters": [{"field": "category", "op": "eq", "value": "tool"}],
        "group_by": ["tool_name", "is_error"], "metrics": [{"function": "count"}],
    },
    "tokens_by_model": {
        "dataset": "spans", **_WINDOW, "filters": [{"field": "category", "op": "eq", "value": "llm"}],
        "group_by": ["request_model", "service_version"],
        "metrics": [
            {"function": "count", "name": "requests"},
            {"function": "sum", "field": "input_tokens"},
            {"function": "sum", "field": "output_tokens"},
        ],
    },
    "tool_errors": {
        "dataset": "spans", **_WINDOW,
        "filters": [{"field": "category", "op": "eq", "value": "tool"},
                    {"field": "is_error", "op": "eq", "value": True}],
    },
    "tool_context": {
        "dataset": "spans", **_WINDOW, "sort": {"field": "start_time", "direction": "asc"}, "limit": MAX_PAGE_SIZE,
    },
    "measurement_names": {
        "dataset": "measurements", **_WINDOW, "group_by": ["name"],
        "metrics": [
            {"function": "count", "name": "events"},
            {"function": "count_distinct", "field": "business_id", "name": "distinct_ids"},
            {"function": "count_distinct", "field": "call_id", "name": "calls"},
        ],
    },
    "bookings_by_branch": {
        "dataset": "measurements", **_WINDOW,
        "filters": [{"field": "name", "op": "eq", "value": "booking_confirmed"}],
        "group_by": ["labels.branch"], "totals": True,
        "metrics": [
            {"function": "count_distinct", "field": "business_id", "name": "bookings"},
            {"function": "count_distinct", "field": "call_id", "name": "calls"},
        ],
    },
}


def _index_status(db) -> dict:
    state = db.execute(f"SELECT revision, reconciled_at FROM {SCHEMA}.index_state").fetchone()
    [coverage] = _named_rows(db.execute(f"""
        SELECT
            (SELECT count(*) FROM {SCHEMA}.traces WHERE start_time IS NULL) AS traces_without_start_time,
            (SELECT count(*) FROM {SCHEMA}.turns WHERE started_at IS NULL) AS turns_without_start_time,
            (SELECT count(*) FROM {SCHEMA}.spans WHERE start_time IS NULL) AS spans_without_start_time,
            (SELECT coalesce(sum(measurements_skipped), 0)::BIGINT FROM {SCHEMA}.traces) AS measurements_skipped,
            (SELECT coalesce(sum(labels_dropped), 0)::BIGINT FROM {SCHEMA}.traces) AS labels_dropped
    """))
    return {
        "ready": True,
        "revision": state[0],
        "reconciled_at": format_timestamp(state[1]),
        **dict(coverage),
    }


def catalog(index: AnalysisSource, selected: DatasetName | None = None) -> Catalog:
    try:
        with _reading(index) as db:
            status = _index_status(db)
    except AnalysisUnavailable:
        status = {"ready": False}
    result = {
        "version": 3,
        "platform": "livekit",
        "index": status,
        "limits": {
            "page_size": MAX_PAGE_SIZE, "window_days": MAX_WINDOW_DAYS, "metrics": MAX_METRICS,
            "examples_per_group": MAX_EXAMPLES, "top_groups": MAX_TOP_GROUPS,
            "query_seconds": QUERY_TIME_LIMIT_MS / 1000,
        },
        "datasets": {
            name: {
                "row_unit": dataset.row_unit,
                "window_field": dataset.window_field,
                "fields": {
                    key: {**asdict(field), "operators": field.operators, "functions": _functions(key, field)}
                    for key, field in dataset.fields.items()
                },
            }
            for name, dataset in DATASETS.items() if selected is None or name == selected
        },
        "examples": {
            name: example for name, example in _EXAMPLES.items()
            if selected is None or example["dataset"] == selected
        },
        "workflows": {
            "reply_overview": (
                "Start with reply_time_by_release. Every dataset windows on the call's start, so a call and all its "
                "rows fall in one window. Replies the caller heard are turns with role agent, status spoken, "
                "has_text true and after_caller_spoke true. The timed share says how many LiveKit timed: it does "
                "not time a reply that restarted because the caller kept talking, often the slowest, so run "
                "untimed_replies and report its estimates separately, as estimates. Percentiles are real values "
                "(quantile_disc), and slowest gives links to the turns. Report coverage with the numbers: calls "
                 "active in the window and calls with matching rows. Numeric aggregates report their value, "
                 "the rows that had a value, and the total rows. Small samples are flagged."
            ),
            "tool_context": (
                "For a small window, one complete span page contains the failed tool rows, later attempts, "
                "and their parents. Follow parent_span_id within each session to determine turn ancestry. "
                "Cite trace_url directly; read more only if the rows needed are missing. A later unflagged "
                "attempt can suggest a retry but does not establish a business outcome."
            ),
            "measurements": (
                "Measurements are facts the agent's own code recorded, such as booking_confirmed when the till "
                "accepted an order. Start with measurement_names to see which exist. Count outcomes with "
                "count_distinct on business_id, so a retry recorded twice counts once; the ID is counted across "
                "everything not grouped, so group by the label that scopes it, such as labels.branch. "
                "index.measurements_skipped counts events that broke the rules and were left out."
            ),
            "labels": (
                "Labels are names the agent gave its calls, such as prompt_version or environment. Every dataset "
                "has them: group, filter or count by one as labels.<key>, and a rows query shows each row's "
                "labels. The release built from a commit is service_version, not a label. Grouped only by "
                "labels and call labels, each group reports calls_active, or null when the calls don't carry "
                "the group's value, such as a label set only on a measurement. index.labels_dropped counts labels "
                "left out for a bad key or value. Finchvox doesn't inspect label values: anyone with a timing "
                "or content key can read them."
            ),
        },
    }
    if selected is not None:
        workflow = {"turns": "reply_overview", "spans": "tool_context", "measurements": "measurements"}.get(selected)
        result["workflows"] = {
            key: explanation for key, explanation in result["workflows"].items() if key in ("labels", workflow)
        }
    return result


def _filter_value(spec: AnalysisField, comparison: Comparison):
    value = comparison.value
    if comparison.op in _NULL_OPERATORS:
        if value is not None:
            raise ValueError(f"{comparison.op} does not take a value")
        return None
    if spec.type in ("timestamp", "string") and isinstance(value, str) and len(value) <= 1024:
        return parse_timestamp(value) if spec.type == "timestamp" else value
    if spec.type == "boolean" and isinstance(value, bool):
        return value
    if type(value) is int and spec.type in ("integer", "number") and abs(value) <= MAX_TIMESTAMP:
        return value
    if type(value) is float and spec.type == "number" and isfinite(value):
        return value
    raise ValueError(f"{comparison.field} requires a {spec.type} value")


def _field(dataset: Dataset, name: str, table: str = "d") -> tuple[AnalysisField, str, list] | None:
    """A field's catalog entry, its SQL expression, and the values that expression binds."""
    if (spec := dataset.fields.get(name)) is not None:
        return spec, f"{table}.{name}", []
    label = _LABEL.fullmatch(name)
    if label and "labels" in dataset.fields:
        return _LABEL_FIELD, f"{table}.labels[?]", [label[1]]
    return None


def _unknown_field(dataset: DatasetName, name: str) -> ValueError:
    """Suggest only schema fields, independent of saved labels and other call data."""
    message = f"{dataset!r} has no field {name!r}"
    if name == "model_name":
        candidate = "request_model"
    else:
        fields = set().union(*(entry.fields for entry in DATASETS.values()))
        candidate = next(iter(get_close_matches(name, sorted(fields), n=1, cutoff=0.65)), None)
    if candidate is not None:
        where = next((key for key, entry in DATASETS.items() if candidate in entry.fields), dataset)
        location = "" if candidate in DATASETS[dataset].fields else f" in {where!r}"
        message += f"; did you mean {candidate!r}{location}?"
    return ValueError(message)


def _condition(dataset: DatasetName, comparison: Comparison) -> tuple[str, list]:
    resolved = _field(DATASETS[dataset], comparison.field)
    if resolved is None:
        raise _unknown_field(dataset, comparison.field)
    if comparison.op not in resolved[0].operators:
        raise ValueError(f"Unsupported condition: {comparison.field} {comparison.op}")
    spec, column, column_values = resolved
    value = _filter_value(spec, comparison)
    if comparison.op in _NULL_OPERATORS:
        return f"{column} {_NULL_OPERATORS[comparison.op]}", column_values
    return f"{column} {_COMPARISONS[comparison.op]} ?", [*column_values, value]


def _offset(cursor: str | None, key: str, status: dict) -> int:
    if cursor is None:
        return 0
    query_key, revision, offset = cursor.split(".")
    if query_key != key:
        raise ValueError("Cursor belongs to a different query")
    if revision != status["revision"]:
        raise IndexChanged
    return int(offset)


def _next_cursor(offset: int, count: int, key: str, status: dict) -> str | None:
    return f"{key}.{status['revision']}.{offset}" if offset < count else None


def _value(spec: AnalysisField, value):
    if value is None:
        return None
    if spec.type == "timestamp":
        return format_timestamp(value)
    if spec.type == "boolean":
        return bool(value)
    return value


def _row(dataset: DatasetName, record: dict) -> dict:
    fields = DATASETS[dataset].fields
    row = {key: _value(fields[key], value) if key in fields else value for key, value in record.items()}
    session_id = row["session_id"]
    if dataset == "calls":
        row["session_url"] = session_url(session_id)
    else:
        row["trace_url"] = span_trace_url(session_id, row["span_id"]) if row["span_id"] else None
    return row


def _projection(dataset: DatasetName) -> str:
    return ", ".join(
        f"d.{key}" for key, field in DATASETS[dataset].fields.items() if field.type != "url" and field.returned
    )


def _metric_sql(request: QueryRequest, dataset: Dataset, index: int, metric: Metric) -> tuple[list[str], list]:
    """SELECT expressions for one metric, aliased m{index}, and their bound values."""
    alias = f"m{index}"
    if metric.field is None:
        return [f"count(*) AS {alias}"], []
    resolved = _field(dataset, metric.field)
    if resolved is None:
        raise _unknown_field(request.dataset, metric.field)
    if metric.function not in _functions(metric.field, resolved[0]):
        raise ValueError(f"{metric.function} is not available on {metric.field}")
    _, column, column_values = resolved
    function = metric.function
    if function == "count":
        return [f"count({column}) AS {alias}"], column_values
    if function == "count_distinct":
        return [f"count(DISTINCT {column}) AS {alias}"], column_values
    if function in _MEASURED_FUNCTIONS:
        calculation = (
            f"quantile_disc({column}, {_PERCENTILES[function]})" if function in _PERCENTILES
            else f"{function}({column})"
        )
        return [f"{calculation} AS {alias}", f"count({column}) AS {alias}_measured"], column_values * 2
    if function == "share":
        condition, values = _condition(request.dataset, Comparison.model_validate(
            {"field": metric.field, "op": metric.op, "value": metric.value},
        ))
        # Out of the rows that have a value: an untimed reply is not "under 3 s".
        # A null test is out of every row, which is how a share of timed replies is asked.
        if metric.op in _NULL_OPERATORS:
            denominator, denominator_values = "count(*)", []
        else:
            denominator, denominator_values = f"count({column})", column_values
        return (
            [f"count(*) FILTER (WHERE {condition}) AS {alias}_n", f"{denominator} AS {alias}_d"],
            [*values, *denominator_values],
        )
    order = "DESC" if function == "slowest" else "ASC"
    ties = ", ".join(f"d.{key}" for key in dataset.ids)
    link = "session_id := d.session_id" + ("" if request.dataset == "calls" else ", span_id := d.span_id")
    examples = (
        f"(list(struct_pack({link}, value := {column}) ORDER BY {column} {order}, {ties}) "
        f"FILTER (WHERE {column} IS NOT NULL))[1:{int(metric.n)}] AS {alias}"
    )
    # The column appears three times, in this order.
    return [examples], column_values * 3


def _example(request: QueryRequest, spec: AnalysisField, item: dict) -> dict:
    example = {**item, "value": _value(spec, item["value"])}
    if request.dataset == "calls":
        example["url"] = session_url(item["session_id"])
    else:
        example["url"] = span_trace_url(item["session_id"], item["span_id"]) if item["span_id"] else None
    return example


def _group(request: QueryRequest, dataset: Dataset, row: dict) -> dict:
    metrics = {}
    warnings = []
    if row["row_count"] < _MIN_SAMPLE:
        warnings.append(f"Only {row['row_count']} matching rows. Small groups can be misleading.")
    for index, metric in enumerate(request.metrics):
        alias = f"m{index}"
        spec = _field(dataset, metric.field)[0] if metric.field else None
        if metric.function == "share":
            matching, total = row[f"{alias}_n"], row[f"{alias}_d"]
            metrics[metric.key] = {"share": matching / total if total else None, "matching": matching, "of": total}
            if total < _MIN_SAMPLE and total != row["row_count"]:
                warnings.append(f"{metric.key} uses only {total} of {row['row_count']} matching rows.")
        elif metric.function in ("slowest", "fastest"):
            metrics[metric.key] = [_example(request, spec, item) for item in row[alias] or []]
        elif metric.function in _MEASURED_FUNCTIONS:
            value = _value(spec, row[alias]) if metric.function in ("min", "max") else row[alias]
            measured = row[f"{alias}_measured"]
            total = row["row_count"]
            metrics[metric.key] = {"value": value, "measured": measured, "of": total}
            if measured < _MIN_SAMPLE and measured != total:
                warnings.append(f"{metric.key} has values for only {measured} of {total} matching rows.")
        else:
            metrics[metric.key] = row[alias]
    return {
        "values": {
            field: _value(_field(dataset, field)[0], row[f"g{index}"]) for index, field in enumerate(request.group_by)
        },
        "row_count": row["row_count"],
        "metrics": metrics,
        "coverage": {"calls_with_rows": row["calls_with_rows"]},
        "warnings": warnings,
    }


def _sort_expression(request: QueryRequest) -> str:
    groups = [f"g{index} NULLS FIRST" for index in range(len(request.group_by))]
    if request.sort is None:
        return ", ".join(groups)
    for index, metric in enumerate(request.metrics):
        if metric.key != request.sort.field:
            continue
        if metric.function in ("slowest", "fastest"):
            raise ValueError("Sort by a metric that gives one value per group")
        alias = f"m{index}"
        value = f"({alias}_n::DOUBLE / NULLIF({alias}_d, 0))" if metric.function == "share" else alias
        return ", ".join([f"{value} {request.sort.direction} NULLS LAST", *groups])
    raise ValueError(f"With metrics, sort by a metric name, not {request.sort.field}")


def _aggregate(db, request: QueryRequest, dataset: Dataset, where: str, where_values: list,
               key: str, status: dict) -> QueryResult:
    group_columns, group_values = [], []
    for index, field in enumerate(request.group_by):
        resolved = _field(dataset, field)
        if resolved is None:
            raise _unknown_field(request.dataset, field)
        if not (resolved[0].groupable or field in _PER_CALL_GROUPS):
            raise ValueError(f"Cannot group by {field}")
        group_columns.append(f"{resolved[1]} AS g{index}")
        group_values += resolved[2]
    if _PER_CALL_GROUPS.intersection(request.group_by) and (
        request.sort is None or request.limit > MAX_TOP_GROUPS
    ):
        raise ValueError(f"Grouping by session_id needs a sort by a metric and a limit of at most {MAX_TOP_GROUPS}")
    selects, select_values = ["count(*) AS row_count", "count(DISTINCT d.call_id) AS calls_with_rows"], []
    for index, metric in enumerate(request.metrics):
        expressions, values = _metric_sql(request, dataset, index, metric)
        selects += expressions
        select_values += values
    order = _sort_expression(request) if request.group_by else ""
    source = f"({dataset.source}) AS d WHERE {where}"
    values = [*select_values, *where_values]

    [totals] = _named_rows(db.execute(f"SELECT {', '.join(selects)} FROM {source}", values))
    window = [parse_timestamp(request.from_time), parse_timestamp(request.to_time)]
    calls = f"({DATASETS['calls'].source}) AS c WHERE c.start_time >= ? AND c.start_time < ?"
    active = db.execute(f"SELECT count(*) FROM {calls}", window).fetchone()[0]
    result = {
        "dataset": request.dataset, "row_unit": dataset.row_unit, "total_count": totals["row_count"],
        "index": status, "next_cursor": None,
        "period": {"from": request.from_time, "to": request.to_time},
        "coverage": {"calls_active": active, "calls_with_rows": totals["calls_with_rows"]},
    }
    if not request.group_by:
        result["groups"] = [_group(request, dataset, totals)]
        return result

    offset = _offset(request.cursor, key, status)
    grouped = f"SELECT {', '.join(group_columns)}, {', '.join(selects)} FROM {source} GROUP BY ALL"
    grouped_values = [*group_values, *values]
    group_count = db.execute(f"SELECT count(*) FROM ({grouped})", grouped_values).fetchone()[0]
    rows = _named_rows(db.execute(
        f"SELECT * FROM ({grouped}) ORDER BY {order} LIMIT ? OFFSET ?", (*grouped_values, request.limit, offset),
    ))
    groups = [_group(request, dataset, row) for row in rows]
    if all(field in _CALL_LABELS or _LABEL.fullmatch(field) for field in request.group_by):
        # Calls active per group, by the call's own labels.
        call_fields = [_field(DATASETS["calls"], field, "c") for field in request.group_by]
        labels = ", ".join(expression for _, expression, _ in call_fields)
        label_values = [value for _, _, values in call_fields for value in values]
        per_group = {
            tuple(row[:-1]): row[-1]
            for row in db.execute(
                f"SELECT {labels}, count(*) FROM {calls} GROUP BY ALL", [*label_values, *window],
            ).fetchall()
        }
        for group, row in zip(groups, rows, strict=True):
            values_key = tuple(row[f"g{index}"] for index in range(len(request.group_by)))
            active_in_group = per_group.get(values_key, 0)
            # Fewer active calls than calls with rows means the group's value came from somewhere
            # the call doesn't carry, such as a label set only on a measurement: no count is honest.
            group["coverage"]["calls_active"] = (
                active_in_group if active_in_group >= row["calls_with_rows"] else None
            )
    result["groups"] = groups
    result["next_cursor"] = _next_cursor(offset + request.limit, group_count, key, status)
    if request.totals:
        result["totals"] = _group(request.model_copy(update={"group_by": []}), dataset, totals)
        result["totals"]["coverage"]["calls_active"] = active
    return result


def query(index: AnalysisSource, request: QueryRequest, *, scope: str = "") -> QueryResult:
    """Use only validated catalog fields in SQL and bind all client values."""
    dataset = DATASETS[request.dataset]
    time_column = f"d.{dataset.window_field}"
    clauses = [f"{time_column} >= ?", f"{time_column} < ?"]
    where_values = [parse_timestamp(request.from_time), parse_timestamp(request.to_time)]
    for comparison in request.filters:
        clause, values = _condition(request.dataset, comparison)
        clauses.append(clause)
        where_values += values
    where = " AND ".join(clauses)
    if not request.metrics:
        sort_field = request.sort.field if request.sort else dataset.window_field
        if sort_field not in dataset.fields:
            raise _unknown_field(request.dataset, sort_field)
        if not dataset.fields[sort_field].sortable:
            raise ValueError(f"Cannot sort by {sort_field}")

    key = hashlib.sha256((scope + request.model_dump_json(exclude={"cursor"})).encode()).hexdigest()[:32]
    with _reading(index) as db:
        status = _index_status(db)
        if request.metrics:
            return _aggregate(db, request, dataset, where, where_values, key, status)
        offset = _offset(request.cursor, key, status)
        source = f"({dataset.source}) AS d WHERE {where}"
        total = db.execute(f"SELECT count(*) FROM {source}", where_values).fetchone()[0]
        direction = request.sort.direction if request.sort else "desc"
        tie_break = ", ".join(f"d.{field}" for field in dataset.ids)
        rows = db.execute(
            f"SELECT {_projection(request.dataset)} FROM {source} "
            f"ORDER BY d.{sort_field} {direction} NULLS LAST, {tie_break} LIMIT ? OFFSET ?",
            (*where_values, request.limit, offset),
        )
        return {
            "dataset": request.dataset, "row_unit": dataset.row_unit, "total_count": total, "index": status,
            "period": {"from": request.from_time, "to": request.to_time},
            "rows": [_row(request.dataset, row) for row in _named_rows(rows)],
            "next_cursor": _next_cursor(offset + request.limit, total, key, status),
        }


def _spans_source() -> str:
    return f"({DATASETS['spans'].source}) AS d"


def list_spans(
    index: AnalysisSource, session_id: str, limit: int, cursor: str | None, *, scope: str = "",
) -> SpanPage | None:
    key = hashlib.sha256(f"{scope}spans/{session_id}/{limit}".encode()).hexdigest()[:32]
    with _reading(index) as db:
        status = _index_status(db)
        offset = _offset(cursor, key, status)
        if not db.execute(f"SELECT 1 FROM {SCHEMA}.traces WHERE session_id = ?", (session_id,)).fetchone():
            return None
        total = db.execute(
            f"SELECT count(*) FROM {SCHEMA}.spans WHERE session_id = ?", (session_id,),
        ).fetchone()[0]
        rows = db.execute(
            f"SELECT {_projection('spans')} FROM {_spans_source()} WHERE d.session_id = ? "
            "ORDER BY d.start_time NULLS LAST, d.span_id LIMIT ? OFFSET ?",
            (session_id, limit, offset),
        )
        return {
            "session_id": session_id,
            "spans": [_row("spans", row) for row in _named_rows(rows)],
            "total_count": total,
            "next_cursor": _next_cursor(offset + limit, total, key, status),
            "index": status,
        }


def _turn_evidence(db, session_id: str, span_id: str, timings: dict) -> dict:
    # UNION deduplicates span IDs, so a damaged parent cycle cannot repeat a step
    # or loop forever. Hidden wrappers are followed but omitted from the result.
    rows = _named_rows(db.execute(f"""
        WITH RECURSIVE descendants(span_id) AS (
            SELECT CAST(? AS VARCHAR)
            UNION
            SELECT s.span_id FROM {SCHEMA}.spans AS s JOIN descendants ON s.parent_span_id = descendants.span_id
            WHERE s.session_id = ?
        )
        SELECT {_projection('spans')}, count(*) OVER () AS step_count
        FROM descendants JOIN {_spans_source()} USING (span_id)
        WHERE d.session_id = ? AND d.span_id != ? AND NOT d.hidden
            AND d.category IN ('llm', 'tts', 'tool')
        ORDER BY d.start_time NULLS LAST, d.span_id LIMIT ?
    """, (span_id, session_id, session_id, span_id, MAX_TURN_STEPS)))
    steps = [_row("spans", row) for row in rows]
    for step in steps:
        del step["step_count"]
    return {
        "timings": timings,
        "step_count": rows[0]["step_count"] if rows else 0,
        "steps": steps,
    }


def get_span(index: AnalysisSource, session_id: str, span_id: str) -> SpanDetail | None:
    with _reading(index) as db:
        status = _index_status(db)
        rows = _named_rows(db.execute(
            f"SELECT {_projection('spans')} FROM {_spans_source()} WHERE d.session_id = ? AND d.span_id = ?",
            (session_id, span_id),
        ))
        if not rows:
            return None
        span = _row("spans", rows[0])
        timings = _named_rows(db.execute(
            f"SELECT {', '.join(_TURN_TIMINGS)} FROM {SCHEMA}.turns WHERE session_id = ? AND span_id = ?",
            (session_id, span_id),
        ))
        turn = _turn_evidence(db, session_id, span_id, timings[0]) if timings else None
        return {"span": span, "turn": turn, "index": status}


class SQLAnalysisReader:
    """Read the public datasets from a consistent SQL snapshot."""

    def __init__(self, index: AnalysisSource):
        self.index = index

    def catalog(self, dataset: DatasetName | None = None) -> Catalog:
        return catalog(self.index, dataset)

    def query(self, request: QueryRequest, *, scope: str = "") -> QueryResult:
        return query(self.index, request, scope=scope)

    def list_spans(self, session_id: str, limit: int, cursor: str | None, *, scope: str = "") -> SpanPage | None:
        return list_spans(self.index, session_id, limit, cursor, scope=scope)

    def get_span(self, session_id: str, span_id: str) -> SpanDetail | None:
        return get_span(self.index, session_id, span_id)
