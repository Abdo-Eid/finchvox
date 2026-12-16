"""Small in-memory reference for storage behavior, with explicit interruption points.

The tests exercise the application boundary through a replaceable fixture. Copies
stand in for transactions and pinned reads. They do not model disk durability or
performance, or prescribe how adapters stage writes and take consistent reads.
"""

import json
from collections import Counter
from copy import deepcopy
from dataclasses import asdict, dataclass, field
from hashlib import sha256
from uuid import uuid4

from finchvox.analysis_query import _span_trace_url
from finchvox.analysis_records import AnalysisRecords, build_analysis_records
from finchvox.analysis_types import QueryRequest, format_timestamp, parse_timestamp
from finchvox.call_catalog import CallMatchConflict, TraceKey
from finchvox.trace_fields import timestamp_nano
from tests.call_catalog_fake import InMemoryCallCatalog


class BatchConflict(ValueError):
    """A batch ID was reused for different input."""


class MissingArtifact(LookupError):
    """A recording reference has no corresponding bytes."""


class StaleCursor(ValueError):
    """The query, its scope, or the published revision changed."""


def _digest(data: object) -> str:
    return sha256(json.dumps(data, sort_keys=True).encode()).hexdigest()


def _time_order(time: int | None) -> tuple[bool, int]:
    return time is None, time or 0


@dataclass(frozen=True)
class TraceRegistration:
    trace: TraceKey
    job_id: str | None = None
    related: bool = False
    session_id: str | None = None


@dataclass(frozen=True)
class Span:
    trace: TraceKey
    data: dict
    archive_key: str | None = None

    @property
    def span_id(self) -> str | None:
        return self.data.get("span_id_hex") or None

    @property
    def order(self) -> tuple:
        return (
            _time_order(timestamp_nano(self.data.get("start_time_unix_nano"))),
            self.trace.deployment_key,
            self.trace.trace_id,
            self.span_id or "",
            self.archive_key or "",
        )


@dataclass(frozen=True)
class Log:
    trace: TraceKey
    source: str
    data: dict
    event_id: str | None = None

    @property
    def order(self) -> tuple[bool, int]:
        time = timestamp_nano(self.data.get("time_unix_nano"))
        observed = timestamp_nano(self.data.get("observed_time_unix_nano"))
        return _time_order(time if time is not None else observed)


@dataclass(frozen=True)
class Document:
    trace: TraceKey
    kind: str
    data: dict
    revision_id: str | None = None


@dataclass(frozen=True)
class Recording:
    trace: TraceKey
    key: str
    playback_start: int | None


@dataclass(frozen=True)
class Batch:
    deployment: str
    batch_id: str
    registrations: tuple[TraceRegistration, ...] = ()
    spans: tuple[Span, ...] = ()
    logs: tuple[Log, ...] = ()
    documents: tuple[Document, ...] = ()
    recordings: tuple[Recording, ...] = ()

    def traces(self) -> set[TraceKey]:
        return {item.trace for item in self.registrations + self.spans + self.logs + self.documents + self.recordings}


@dataclass(frozen=True)
class Receipt:
    accepted: int = 0
    duplicates: int = 0
    conflicts: int = 0
    rejected: int = 0


@dataclass
class _Evidence:
    spans: dict[tuple[TraceKey, str, str], Span] = field(default_factory=dict)
    logs: dict[tuple, Log] = field(default_factory=dict)
    documents: dict[tuple[TraceKey, str], dict] = field(default_factory=dict)
    document_history: dict[tuple[TraceKey, str, str, str], str] = field(default_factory=dict)
    recordings: dict[TraceKey, Recording] = field(default_factory=dict)
    recording_history: dict[tuple[TraceKey, str], Recording] = field(default_factory=dict)
    projections: dict[TraceKey, AnalysisRecords] = field(default_factory=dict)

    def spans_for(self, trace: TraceKey) -> tuple[Span, ...]:
        return tuple(sorted((span for span in self.spans.values() if span.trace == trace), key=lambda s: s.order))

    def tables(self):
        return (
            (self.spans, lambda key, row: key[0]),
            (self.logs, lambda key, row: row.trace),
            (self.documents, lambda key, row: key[0]),
            (self.document_history, lambda key, row: key[0]),
            (self.recordings, lambda key, row: key),
            (self.recording_history, lambda key, row: key[0]),
            (self.projections, lambda key, row: key),
        )


@dataclass
class _Published:
    catalog: InMemoryCallCatalog = field(default_factory=InMemoryCallCatalog)
    evidence: _Evidence = field(default_factory=_Evidence)
    revision: str = field(default_factory=lambda: uuid4().hex)


@dataclass
class _Deletion:
    traces: set[TraceKey]
    jobs: set[str]
    artifact_keys: set[str] = field(default_factory=set)

    def targets(self, batch: Batch) -> set[TraceKey]:
        return (self.traces & batch.traces()) | {
            registration.trace for registration in batch.registrations if registration.job_id in self.jobs
        }

    def track_pending_recordings(self, batch: Batch) -> None:
        targets = self.targets(batch)
        self.artifact_keys.update(recording.key for recording in batch.recordings if recording.trace in targets)


def _put_first(table: dict, key, value) -> str:
    if key not in table:
        table[key] = value
        return "accepted"
    return "duplicates" if table[key] == value else "conflicts"


class InMemoryStorage:
    def __init__(self):
        self._published = _Published()
        self._pending: dict[tuple[str, str], Batch] = {}
        self._receipts: dict[tuple[str, str], tuple[str, Receipt]] = {}
        self._artifacts: dict[str, bytes] = {}
        self._deletions: dict[tuple[str, str], _Deletion] = {}
        self._retired_traces: set[TraceKey] = set()
        self._retired_jobs: set[tuple[str, str]] = set()

    def stage(self, batch: Batch) -> None:
        if any(trace.deployment_key != batch.deployment for trace in batch.traces()):
            raise ValueError("A batch belongs to one collector deployment")
        key = batch.deployment, batch.batch_id
        if key in self._receipts:
            if _digest(asdict(batch)) != self._receipts[key][0]:
                raise BatchConflict(key)
        elif key in self._pending:
            if _digest(asdict(batch)) != _digest(asdict(self._pending[key])):
                raise BatchConflict(key)
        else:
            self._pending[key] = deepcopy(batch)

    def abandon(self, deployment: str, batch_id: str) -> None:
        self._pending.pop((deployment, batch_id), None)

    def is_pending(self, deployment: str, batch_id: str) -> bool:
        return (deployment, batch_id) in self._pending

    def publish(self, deployment: str, batch_id: str) -> Receipt:
        key = deployment, batch_id
        if key in self._receipts:
            return self._receipts[key][1]
        batch = self._pending[key]
        published = deepcopy(self._published)
        counts: Counter[str] = Counter()
        blocked = set(self._retired_traces)
        membership_changed = False
        for registration in batch.registrations:
            trace = registration.trace
            if trace in blocked or (deployment, registration.job_id) in self._retired_jobs:
                blocked.add(trace)
                continue
            previous = published.catalog.link_related_trace(trace)
            try:
                if registration.related:
                    link = published.catalog.link_related_trace(trace, job_id=registration.job_id)
                else:
                    link = published.catalog.register_conversation(
                        trace, job_id=registration.job_id, session_id=registration.session_id,
                    )
            except CallMatchConflict:
                counts["conflicts"] += 1
                blocked.add(trace)
            else:
                membership_changed |= link != previous

        projections = _publish_evidence(published, batch, blocked, counts, self._artifacts)
        for trace in projections:
            evidence = published.evidence
            link = published.catalog.link_related_trace(trace)
            analysis = build_analysis_records(
                link.session_id, [span.data for span in evidence.spans_for(trace)],
                evidence.documents.get((trace, "report")),
            )
            if analysis is not None:
                evidence.projections[trace] = analysis
        receipt = Receipt(**counts)
        if receipt.accepted or membership_changed:
            published.revision = uuid4().hex
        self._published = published
        self._receipts[key] = _digest(asdict(batch)), receipt
        del self._pending[key]
        return receipt

    def read(self, deployment: str, *, allowed_calls: set[str] | None = None) -> "ReadView":
        # Published state is replaced, so an already-open view keeps one revision.
        scope = None if allowed_calls is None else frozenset(allowed_calls)
        return ReadView(self._published, self._artifacts.copy(), deployment, scope)

    def move_related_trace(self, trace: TraceKey, call_id: str) -> None:
        published = deepcopy(self._published)
        published.catalog.move_related_trace(trace, call_id)
        published.revision = uuid4().hex
        self._published = published

    def write_artifact(self, key: str, data: bytes) -> None:
        if _put_first(self._artifacts, key, data) == "conflicts":
            raise ValueError("Artifact keys are immutable")

    def queue_recording(self, upload_id: str, recording: Recording) -> str:
        if recording.trace in self._retired_traces:
            return "rejected"
        if recording.key not in self._artifacts:
            raise MissingArtifact(recording.key)
        deployment = recording.trace.deployment_key
        self.stage(Batch(deployment, upload_id, recordings=(recording,)))
        if self.is_pending(deployment, upload_id):
            return "queued"
        _, receipt = self._receipts[deployment, upload_id]
        return "committed" if receipt.accepted or receipt.duplicates else "rejected"

    def drop_artifact(self, key: str) -> None:
        self._artifacts.pop(key, None)

    def artifact_exists(self, key: str) -> bool:
        return key in self._artifacts

    def has_evidence(self, trace: TraceKey) -> bool:
        return any(trace_of(key, row) == trace for table, trace_of in self._published.evidence.tables()
                   for key, row in table.items())

    def _affected_batches(self, deployment: str, deletion: _Deletion):
        return [
            batch for (owner, _), batch in self._pending.items()
            if owner == deployment and deletion.targets(batch)
        ]

    def hide_call(self, deployment: str, call_id: str) -> str:
        key = deployment, call_id
        if key not in self._deletions:
            published = deepcopy(self._published)
            traces, jobs = published.catalog.retire_call(deployment, call_id)
            if not traces:
                raise LookupError(call_id)
            deletion = _Deletion(traces, jobs)
            deletion.artifact_keys.update(
                artifact_key for trace, artifact_key in published.evidence.recording_history if trace in traces
            )
            for batch in self._affected_batches(deployment, deletion):
                deletion.track_pending_recordings(batch)
            self._deletions[key] = deletion
            self._retired_traces.update(traces)
            self._retired_jobs.update((deployment, job) for job in jobs)
            published.revision = uuid4().hex
            self._published = published
        return self._delete_status(deployment, self._deletions[key])

    def purge_evidence(self, deployment: str, call_id: str) -> str:
        deletion = self._deletions[deployment, call_id]
        for batch in self._affected_batches(deployment, deletion):
            deletion.track_pending_recordings(batch)
            self.abandon(deployment, batch.batch_id)
        published = deepcopy(self._published)
        for table, trace_of in published.evidence.tables():
            for key in [key for key, row in table.items() if trace_of(key, row) in deletion.traces]:
                del table[key]
        self._published = published
        return self._delete_status(deployment, deletion)

    def purge_artifacts(self, deployment: str, call_id: str) -> str:
        deletion = self._deletions[deployment, call_id]
        for key in deletion.artifact_keys:
            self.drop_artifact(key)
        return self._delete_status(deployment, deletion)

    def _delete_status(self, deployment: str, deletion: _Deletion) -> str:
        if (any(self.has_evidence(trace) for trace in deletion.traces)
                or self._affected_batches(deployment, deletion)
                or deletion.artifact_keys & self._artifacts.keys()):
            return "pending"
        return "complete"


def _publish_evidence(
    published: _Published, batch: Batch, blocked: set[TraceKey], counts: Counter[str], artifacts: dict[str, bytes],
) -> set[TraceKey]:
    evidence = published.evidence
    linked = {
        trace for trace in batch.traces() - blocked
        if published.catalog.link_related_trace(trace) is not None
    }
    refresh = set()
    for span in batch.spans:
        if span.trace not in linked or not (span.span_id or span.archive_key):
            counts["rejected"] += 1
            continue
        identity = (span.trace, "span", span.span_id) if span.span_id else (span.trace, "archive", span.archive_key)
        outcome = _put_first(evidence.spans, identity, span)
        counts[outcome] += 1
        if outcome == "accepted":
            refresh.add(span.trace)

    # Adapters hash the original OTLP export envelope before splitting
    # or matching. These synthetic envelopes contain only the supplied records.
    if batch.logs:
        envelope = _digest([asdict(log) for log in batch.logs])
    for position, log in enumerate(batch.logs):
        if log.trace not in linked:
            counts["rejected"] += 1
            continue
        identity = (
            (batch.deployment, "source", log.source, log.event_id)
            if log.event_id else (batch.deployment, "envelope", envelope, position)
        )
        counts[_put_first(evidence.logs, identity, log)] += 1

    for document in batch.documents:
        if document.trace not in linked:
            counts["rejected"] += 1
            continue
        target = document.trace, document.kind
        digest = _digest(document.data)
        content_key = (*target, "content", digest)
        identity = (*target, "revision", document.revision_id) if document.revision_id else content_key
        outcome = _put_first(evidence.document_history, identity, digest)
        counts[outcome] += 1
        if outcome == "accepted":
            evidence.document_history[content_key] = digest
            evidence.documents[target] = document.data
            if document.kind == "report":
                refresh.add(document.trace)

    for recording in batch.recordings:
        if recording.trace not in linked:
            counts["rejected"] += 1
            continue
        identity = recording.trace, recording.key
        outcome = _put_first(evidence.recording_history, identity, recording)
        counts[outcome] += 1
        if outcome == "accepted":
            if recording.key not in artifacts:
                raise MissingArtifact(recording.key)
            evidence.recordings[recording.trace] = recording
    return refresh


@dataclass(frozen=True)
class TraceEvidence:
    spans: tuple[Span, ...]
    logs: tuple[Log, ...]
    documents: dict[str, dict]
    analysis: AnalysisRecords | None


@dataclass(frozen=True)
class Page[T]:
    rows: list[T]
    total_count: int
    next_cursor: str | None


class ReadView:
    def __init__(
        self, published: _Published, artifacts: dict[str, bytes], deployment: str, scope: frozenset[str] | None,
    ):
        self._published = published
        self._artifacts = artifacts
        self.deployment = deployment
        self.scope = scope
        self.revision = published.revision

    def link(self, trace: TraceKey):
        if trace.deployment_key != self.deployment:
            return None
        link = self._published.catalog.link_related_trace(trace)
        if link is None or (self.scope is not None and link.call_id not in self.scope):
            return None
        return link

    def call_traces(self, call_id: str) -> set[TraceKey]:
        if self.scope is not None and call_id not in self.scope:
            return set()
        return self._published.catalog.call_traces(self.deployment, call_id)

    def _resolve(self, session_id: str) -> TraceKey | None:
        trace = self._published.catalog.replay_trace(self.deployment, session_id)
        return trace if trace is not None and self.link(trace) is not None else None

    def trace(self, session_id: str) -> TraceEvidence | None:
        trace = self._resolve(session_id)
        if trace is None:
            return None
        evidence = self._published.evidence
        logs = sorted(
            (log.order, identity, log) for identity, log in evidence.logs.items() if log.trace == trace
        )
        return deepcopy(TraceEvidence(
            spans=evidence.spans_for(trace),
            logs=tuple(log for _, _, log in logs),
            documents={kind: doc for (target, kind), doc in evidence.documents.items() if target == trace},
            analysis=evidence.projections.get(trace),
        ))

    def recording(self, session_id: str) -> tuple[bytes, int | None] | None:
        recording = self._published.evidence.recordings.get(self._resolve(session_id))
        if recording is None:
            return None
        if recording.key not in self._artifacts:
            raise MissingArtifact(recording.key)
        return self._artifacts[recording.key], recording.playback_start

    def span_url(self, span: Span) -> str | None:
        link = self.link(span.trace)
        if link is not None and span.span_id:
            return _span_trace_url(link.session_id, span.span_id)
        return None

    def _page[T](self, rows: list[T], total: int, limit: int, shape: str, cursor: str | None) -> Page[T]:
        query_key = _digest([
            self.deployment, sorted(self.scope) if self.scope is not None else None, shape,
        ])[:32]
        offset = 0
        if cursor is not None:
            key, revision, position = cursor.split(".")
            if key != query_key or revision != self.revision:
                raise StaleCursor(cursor)
            offset = int(position)
        next_offset = offset + limit
        next_cursor = f"{query_key}.{self.revision}.{next_offset}" if next_offset < len(rows) else None
        return Page(rows[offset:next_offset], total, next_cursor)

    def call_spans(self, call_id: str, *, limit: int, cursor: str | None = None) -> Page[Span]:
        evidence = self._published.evidence
        spans = sorted(
            (span for trace in self.call_traces(call_id) for span in evidence.spans_for(trace)),
            key=lambda span: span.order,
        )
        return deepcopy(self._page(spans, len(spans), limit, f"call/{call_id}/spans/{limit}", cursor))

    def query(self, request: QueryRequest) -> Page[dict]:
        """Just the public query shapes exercised here; use API tests for full coverage.

        Calls group their visible traces and start at the earliest one; every
        dataset windows on that call start.
        """
        assert request.sort is None
        start, end = parse_timestamp(request.from_time), parse_timestamp(request.to_time)
        calls: dict[str, list[AnalysisRecords]] = {}
        for trace, records in self._published.evidence.projections.items():
            if (link := self.link(trace)) is not None:
                calls.setdefault(link.call_id, []).append(records)
        starts = {
            call: min((records.trace.start_time for records in traces if records.trace.start_time is not None),
                      default=None)
            for call, traces in calls.items()
        }
        in_window = sorted(
            (call for call, call_start in starts.items() if call_start is not None and start <= call_start < end),
            key=lambda call: (-starts[call], call),
        )
        if request.dataset == "calls":
            assert not request.filters and not request.group_by
            items = [{
                "session_id": min(calls[call], key=lambda records: records.trace.start_time or 0).trace.session_id,
                "start_time": format_timestamp(starts[call]),
                "trace_count": len(calls[call]),
            } for call in in_window]
        else:
            assert request.dataset == "turns"
            turns = [(turn, starts[call]) for call in in_window for records in calls[call] for turn in records.turns]
            for comparison in request.filters:
                assert comparison.field == "reply_latency_ms" and comparison.op == "not_null"
                turns = [(turn, call_start) for turn, call_start in turns if turn.reply_latency_ms is not None]
            items = [
                asdict(turn) | {"started_at": format_timestamp(turn.started_at),
                                "call_start": format_timestamp(call_start)}
                for turn, call_start in turns
            ]
        total = len(items)
        if request.metrics:
            assert [metric.function for metric in request.metrics] == ["count"]
            assert request.group_by == ["reply_latency_source"]
            groups = Counter(item["reply_latency_source"] for item in items)
            rows = [
                {"values": {"reply_latency_source": source}, "metrics": {"count": groups[source]}}
                for source in sorted(groups, key=lambda source: source or "")
            ]
        else:
            rows = items
        return self._page(rows, total, request.limit, request.model_dump_json(exclude={"cursor"}), request.cursor)
