"""Application-level storage cases. Swap the fixture to exercise a real layout."""

from dataclasses import replace

import pytest

from finchvox.analysis_types import QueryRequest, parse_timestamp
from finchvox.call_catalog import TraceKey
from finchvox.collector.livekit_reports import livekit_report_job_id
from tests.storage_contract_fake import (
    Batch,
    BatchConflict,
    Document,
    InMemoryStorage,
    Log,
    MissingArtifact,
    Recording,
    Span,
    StaleCursor,
    TraceRegistration,
)

DEPLOYMENT = "test"
CONVERSATION = TraceKey(DEPLOYMENT, "1" * 32)
RELATED = TraceKey(DEPLOYMENT, "2" * 32)
NEXT_CONVERSATION = TraceKey(DEPLOYMENT, "3" * 32)
FIRST_JOB = "AJ_order"
NEXT_JOB = "AJ_booking"
ALIAS = "saved-before-cutover"
START = parse_timestamp("2026-12-10T09:00:00.123456789Z")
SAME_SPAN_ID = "1" * 16


@pytest.fixture(params=[InMemoryStorage], ids=["memory"])
def storage(request):
    return request.param()


def make_span(trace, span_id, *, start=START, end=START, name="agent_session", **fields):
    data = {
        "span_id_hex": span_id,
        "trace_id_hex": trace.trace_id,
        "name": name,
        "start_time_unix_nano": str(start) if start is not None else None,
        "end_time_unix_nano": str(end) if end is not None else None,
        "resource": {"attributes": [{"key": "service.name", "value": {"string_value": "agent"}}]},
        **fields,
    }
    return Span(trace, data)


def submit(storage, batch_id, *, deployment=DEPLOYMENT, **evidence):
    batch = Batch(deployment, batch_id, **evidence)
    storage.stage(batch)
    return storage.publish(deployment, batch_id)


def add_call(storage, trace=CONVERSATION, *, job=FIRST_JOB, alias=None):
    submit(
        storage, f"call-{trace.trace_id}", deployment=trace.deployment_key,
        registrations=(TraceRegistration(trace, job, session_id=alias),),
        spans=(make_span(trace, SAME_SPAN_ID),),
    )
    return storage.read(trace.deployment_key).link(trace)


def calls(dataset="calls", **options):
    return QueryRequest.model_validate({
        "dataset": dataset,
        "from": "2026-12-10T09:00:00.123456789Z",
        "to": "2026-12-10T09:00:00.123456791Z",
        **options,
    })


def timed(trace):
    """Reply timings on a trace's turn rows, linked to a turn or not."""
    return [row.reply_latency_ms for row in trace.analysis.turns if row.reply_latency_ms is not None]


def test_raw_values_keep_nanoseconds_types_and_zero(storage):
    submit(
        storage, "raw-values",
        registrations=(TraceRegistration(CONVERSATION, FIRST_JOB),),
        spans=(
            make_span(
                CONVERSATION, SAME_SPAN_ID, start=START + 1, end=START + 1,
                attributes=[{"key": "details", "value": {"array_value": {"values": [
                    {"bool_value": False}, {"int_value": "9007199254740993"},
                    {"kvlist_value": {"values": [{"key": "raw", "value": {"bytes_value": "AAE="}}]}},
                ]}}}],
            ),
            make_span(CONVERSATION, "2" * 16, start=None, end=None, name="llm_request"),
        ),
        logs=(Log(CONVERSATION, "worker", {
            "time_unix_nano": str(START + 1),
            "body": {"kvlist_value": {"values": [{"key": "success", "value": {"bool_value": False}}]}},
            "attributes": [{"key": "counter", "value": {"int_value": "0"}}],
        }),),
    )

    trace = storage.read(DEPLOYMENT).trace(CONVERSATION.trace_id)
    assert trace.spans[0].data["start_time_unix_nano"] == "1796893200123456790"
    values = trace.spans[0].data["attributes"][0]["value"]["array_value"]["values"]
    assert values[0]["bool_value"] is False
    assert values[1]["int_value"] == "9007199254740993"
    assert values[2]["kvlist_value"]["values"][0]["value"] == {"bytes_value": "AAE="}
    assert trace.logs[0].data["body"]["kvlist_value"]["values"][0]["value"]["bool_value"] is False
    assert trace.logs[0].data["attributes"][0]["value"] == {"int_value": "0"}
    rows = {row.span_id: row for row in trace.analysis.spans}
    assert rows[SAME_SPAN_ID].start_time == START + 1
    assert rows[SAME_SPAN_ID].duration_ms == 0
    assert rows["2" * 16].duration_ms is None


def test_call_page_orders_ties_and_missing_times_and_keeps_trace_scoped_ids(storage):
    add_call(storage, alias=ALIAS)
    first = make_span(RELATED, "4" * 16, start=START - 1)
    tied = make_span(RELATED, SAME_SPAN_ID, parent_span_id_hex="5" * 16)
    absent = make_span(CONVERSATION, "5" * 16, start=None, end=None)
    submit(
        storage, "out-of-order",
        registrations=(TraceRegistration(RELATED, FIRST_JOB, related=True),),
        spans=(absent, tied, first),
    )
    view = storage.read(DEPLOYMENT)
    call_id = view.link(CONVERSATION).call_id
    first_page = view.call_spans(call_id, limit=2)
    assert [(span.trace, span.span_id) for span in first_page.rows] == [
        (RELATED, "4" * 16), (CONVERSATION, SAME_SPAN_ID),
    ]
    assert first_page.total_count == 4
    second_page = view.call_spans(call_id, limit=2, cursor=first_page.next_cursor)
    assert [(span.trace, span.span_id) for span in second_page.rows] == [
        (RELATED, SAME_SPAN_ID), (CONVERSATION, "5" * 16),
    ]
    assert second_page.next_cursor is None
    assert view.span_url(second_page.rows[0]) == f"/sessions/{RELATED.trace_id}#trace?span={SAME_SPAN_ID}"
    assert view.span_url(first_page.rows[1]) == f"/sessions/{ALIAS}#trace?span={SAME_SPAN_ID}"
    related = view.trace(RELATED.trace_id)
    cited = next(span for span in related.analysis.spans if span.span_id == SAME_SPAN_ID)
    assert cited.parent_span_id == "5" * 16
    assert not any(span.span_id == cited.parent_span_id for span in related.spans)


def test_first_published_span_wins_and_validation_conflicts_and_retries_are_distinct(storage):
    root = TraceRegistration(CONVERSATION, FIRST_JOB)
    later = parse_timestamp("2027-01-10T09:00:00.123456789Z")
    original = make_span(CONVERSATION, SAME_SPAN_ID)
    conflicting = make_span(CONVERSATION, SAME_SPAN_ID, start=later, end=later)
    invalid = make_span(CONVERSATION, "")
    storage.stage(Batch(DEPLOYMENT, "staged-first", registrations=(root,), spans=(conflicting,)))
    receipt = submit(
        storage, "published-first", registrations=(root,),
        spans=(original, conflicting, original, invalid),
    )
    assert (receipt.accepted, receipt.duplicates, receipt.conflicts, receipt.rejected) == (1, 1, 1, 1)
    assert storage.publish(DEPLOYMENT, "staged-first").conflicts == 1
    view = storage.read(DEPLOYMENT)
    assert view.trace(CONVERSATION.trace_id).spans == (original,)
    assert view.query(calls()).total_count == 1
    assert submit(storage, "repeat", registrations=(root,), spans=(original,)).duplicates == 1
    assert storage.read(DEPLOYMENT).revision == view.revision


def test_publish_rechecks_projections_after_another_batch_changes_the_trace(storage):
    add_call(storage)
    storage.stage(Batch(
        DEPLOYMENT, "staged-report",
        documents=(Document(CONVERSATION, "report", report([1.5, 2])),),
    ))
    turn = make_span(
        CONVERSATION, "2" * 16, name="agent_turn", parent_span_id_hex=SAME_SPAN_ID,
        attributes=[{"key": "lk.e2e_latency", "value": {"double_value": 0.0}}],
    )
    submit(storage, "new-turn", spans=(turn,))
    storage.publish(DEPLOYMENT, "staged-report")

    trace = storage.read(DEPLOYMENT).trace(CONVERSATION.trace_id)
    assert trace.documents["report"] == report([1.5, 2])
    [reply] = [row for row in trace.analysis.turns if row.reply_latency_ms is not None]
    assert (reply.reply_latency_source, reply.span_id, reply.reply_latency_ms) == ("span", turn.span_id, 0)


def test_idless_legacy_rows_keep_archive_keys_without_invented_span_links(storage):
    add_call(storage, alias=ALIAS)
    first = replace(make_span(CONVERSATION, ""), archive_key="trace.jsonl:2")
    second = replace(make_span(CONVERSATION, ""), archive_key="trace.jsonl:3")
    assert submit(storage, "import", spans=(first, second)).accepted == 2
    assert submit(storage, "reimport", spans=(first, second)).duplicates == 2
    view = storage.read(DEPLOYMENT)
    rows = view.trace(ALIAS).spans
    assert [span.archive_key for span in rows if not span.span_id] == [
        "trace.jsonl:2", "trace.jsonl:3",
    ]
    assert all(view.span_url(span) is None for span in rows if not span.span_id)


def test_unkeyed_log_retry_deduplication_retains_occurrences_and_falls_back_to_observed_time(storage):
    add_call(storage)
    repeated = Log(CONVERSATION, "worker", {
        "body": {"string_value": "fallback"},
        "observed_time_unix_nano": str(START),
    })
    event = Log(CONVERSATION, "worker", {
        "body": {"string_value": "event"},
        "time_unix_nano": str(START - 1),
        "observed_time_unix_nano": str(START + 1),
    })
    absent = Log(CONVERSATION, "worker", {"body": {"string_value": "unknown"}})
    envelope = (absent, repeated, repeated, event)
    same_envelope = (absent, replace(repeated, data=dict(reversed(list(repeated.data.items())))), repeated, event)
    assert submit(storage, "unkeyed", logs=envelope).accepted == 4
    assert submit(storage, "exact-retry", logs=same_envelope).duplicates == 4
    assert storage.read(DEPLOYMENT).trace(CONVERSATION.trace_id).logs == (
        event, repeated, repeated, absent,
    )
    # Without a source event ID there is no proof that a regrouped record is a retry.
    assert submit(storage, "regrouped", logs=(repeated,)).accepted == 1
    assert len(storage.read(DEPLOYMENT).trace(CONVERSATION.trace_id).logs) == 5


def test_keyed_log_identity_is_scoped_to_the_emitter_and_deployment(storage):
    add_call(storage)
    first = Log(CONVERSATION, "worker", {"body": {"int_value": "0"}}, event_id="event-1")
    other_emitter = replace(first, source="other-worker")
    assert submit(storage, "source-ids", logs=(first, other_emitter)).accepted == 2
    assert submit(storage, "regrouped-id", logs=(first,)).duplicates == 1
    assert submit(storage, "changed-id", logs=(replace(first, data={"body": {"int_value": "1"}}),)).conflicts == 1

    other_trace = TraceKey("other", CONVERSATION.trace_id)
    other = add_call(storage, other_trace)
    assert submit(
        storage, "source-ids", deployment="other", logs=(replace(first, trace=other_trace),),
    ).accepted == 1
    assert storage.read("other").trace(other.session_id).logs == (replace(first, trace=other_trace),)
    assert len(storage.read(DEPLOYMENT).trace(CONVERSATION.trace_id).logs) == 2


def report(latencies):
    return {"chat_history": {"items": [
        {
            "type": "message", "role": "assistant", "content": [f"Reply {index}"],
            "metrics": {"e2e_latency": latency},
        }
        for index, latency in enumerate(latencies)
    ]}}


def test_retried_report_cannot_replace_newer_evidence_or_double_count_replies(storage):
    add_call(storage)
    old = Document(CONVERSATION, "report", report([0]))
    new = Document(CONVERSATION, "report", report([1.5, 2]))
    submit(storage, "old-report", documents=(old,))
    before = storage.read(DEPLOYMENT).trace(CONVERSATION.trace_id)
    assert timed(before) == [0]
    submit(storage, "replacement-report", documents=(new,))
    assert submit(storage, "delayed-report-retry", documents=(old,)).duplicates == 1

    view = storage.read(DEPLOYMENT)
    trace = view.trace(CONVERSATION.trace_id)
    assert trace.documents["report"] == new.data
    assert timed(trace) == [1500, 2000]

    explicit = replace(old, revision_id="operator-restore-1")
    assert submit(storage, "restore-report", documents=(explicit,)).accepted == 1
    assert submit(storage, "restore-retry", documents=(explicit,)).duplicates == 1
    assert timed(storage.read(DEPLOYMENT).trace(CONVERSATION.trace_id)) == [0]


def test_environment_retries_are_target_scoped_and_cannot_reinstate_old_values(storage):
    add_call(storage)
    add_call(storage, NEXT_CONVERSATION, job=NEXT_JOB)
    old = Document(CONVERSATION, "environment", {"version": "1.9.1", "sample": {"ok": True}})
    new = replace(old, data={"version": "1.9.2"})
    other = replace(old, trace=NEXT_CONVERSATION)
    assert submit(storage, "environment-one", documents=(old, other)).accepted == 2
    assert submit(storage, "environment-two", documents=(new,)).accepted == 1
    assert submit(storage, "old-environment-retry", documents=(old,)).duplicates == 1
    view = storage.read(DEPLOYMENT)
    assert view.trace(CONVERSATION.trace_id).documents["environment"] == new.data
    assert view.trace(NEXT_CONVERSATION.trace_id).documents["environment"] == old.data


@pytest.mark.parametrize("discard_stage", [False, True], ids=["resume-stage", "abandon-and-retry"])
def test_later_publication_never_exposes_a_pending_batch_and_ack_retry_is_idempotent(storage, discard_stage):
    batch = Batch(
        DEPLOYMENT, "first", registrations=(TraceRegistration(CONVERSATION, FIRST_JOB),),
        spans=(make_span(CONVERSATION, SAME_SPAN_ID),),
        documents=(Document(CONVERSATION, "report", report([0])),),
    )
    storage.stage(batch)
    assert storage.read(DEPLOYMENT).trace(CONVERSATION.trace_id) is None
    add_call(storage, NEXT_CONVERSATION, job=NEXT_JOB)
    view = storage.read(DEPLOYMENT)
    assert view.link(CONVERSATION) is None
    assert view.query(calls()).total_count == 1
    if discard_stage:
        storage.abandon(DEPLOYMENT, batch.batch_id)
    storage.stage(batch)
    first_receipt = storage.publish(DEPLOYMENT, batch.batch_id)
    assert first_receipt.accepted == 2
    view = storage.read(DEPLOYMENT)
    link = view.link(CONVERSATION)
    assert view.query(calls()).total_count == 2
    assert timed(view.trace(link.session_id)) == [0]

    storage.stage(batch)  # The publish response was lost.
    assert storage.publish(DEPLOYMENT, batch.batch_id) == first_receipt
    retry_view = storage.read(DEPLOYMENT)
    assert retry_view.revision == view.revision
    assert retry_view.link(CONVERSATION) == link
    assert retry_view.query(calls()).total_count == 2
    with pytest.raises(BatchConflict):
        storage.stage(replace(batch, documents=()))


def test_query_rows_totals_groups_and_membership_use_one_revision(storage):
    first = add_call(storage, alias=ALIAS)
    second = add_call(storage, NEXT_CONVERSATION, job=NEXT_JOB)
    submit(
        storage, "related", registrations=(TraceRegistration(RELATED, FIRST_JOB, related=True),),
        spans=(make_span(RELATED, SAME_SPAN_ID, start=START + 1, end=START + 1),),
        documents=(Document(RELATED, "report", report([0])),),
    )
    query = calls("turns", filters=[{"field": "reply_latency_ms", "op": "not_null"}])
    group = calls("turns", metrics=[{"function": "count"}], group_by=["reply_latency_source"])
    before = storage.read(DEPLOYMENT, allowed_calls={first.call_id})
    page = storage.read(DEPLOYMENT).query(calls(limit=1))
    storage.move_related_trace(RELATED, second.call_id)

    assert before.query(calls()).total_count == 1  # Two traces, one call.
    assert page.total_count == 2 and page.next_cursor is not None
    assert before.call_traces(first.call_id) == {CONVERSATION, RELATED}
    [measured] = before.query(query).rows
    assert (measured["reply_latency_ms"], measured["reply_latency_source"]) == (0, "livekit_session_report")
    # The related trace starts later, but its rows belong to the call's window.
    assert measured["call_start"] == "2026-12-10T09:00:00.123456789Z"
    assert before.query(group).rows == [
        {"values": {"reply_latency_source": "livekit_session_report"}, "metrics": {"count": 1}},
    ]
    after = storage.read(DEPLOYMENT, allowed_calls={first.call_id})
    assert after.call_traces(first.call_id) == {CONVERSATION}
    assert after.query(query).total_count == 0
    assert after.trace(RELATED.trace_id) is None
    with pytest.raises(StaleCursor):
        storage.read(DEPLOYMENT).query(calls(limit=1, cursor=page.next_cursor))
    allowed = storage.read(DEPLOYMENT, allowed_calls={second.call_id})
    assert allowed.call_traces(second.call_id) == {RELATED, NEXT_CONVERSATION}
    assert timed(allowed.trace(RELATED.trace_id)) == [0]
    assert storage.read(DEPLOYMENT).query(calls()).total_count == 2  # calls, not traces


def test_page_cursor_rejects_a_different_query_or_scope_even_without_a_write(storage):
    first = add_call(storage)
    add_call(storage, NEXT_CONVERSATION, job=NEXT_JOB)
    view = storage.read(DEPLOYMENT)
    page = view.query(calls(limit=1))
    assert page.total_count == 2 and page.next_cursor is not None
    next_page = view.query(calls(limit=1, cursor=page.next_cursor))
    assert next_page.total_count == 2
    assert next_page.rows[0]["session_id"] != page.rows[0]["session_id"]
    assert next_page.next_cursor is None
    with pytest.raises(StaleCursor):
        view.query(calls(limit=2, cursor=page.next_cursor))
    with pytest.raises(StaleCursor):
        storage.read(DEPLOYMENT, allowed_calls={first.call_id}).query(
            calls(limit=1, cursor=page.next_cursor),
        )


def test_queued_recording_ack_only_confirms_pending_bytes(storage):
    add_call(storage, alias=ALIAS)
    recording = Recording(CONVERSATION, "queued", None)
    with pytest.raises(MissingArtifact):
        storage.queue_recording("upload", recording)
    assert not storage.is_pending(DEPLOYMENT, "upload")
    storage.write_artifact("queued", b"synthetic recording")
    assert storage.queue_recording("upload", recording) == "queued"
    assert storage.queue_recording("upload", recording) == "queued"
    assert storage.read(DEPLOYMENT).recording(ALIAS) is None
    assert storage.publish(DEPLOYMENT, "upload").accepted == 1
    assert storage.read(DEPLOYMENT).recording(ALIAS) == (b"synthetic recording", None)
    assert not storage.is_pending(DEPLOYMENT, "upload")


def test_recording_replacement_switches_bytes_and_playback_start_together(storage):
    add_call(storage, alias=ALIAS)
    assert storage.read(DEPLOYMENT).recording(ALIAS) is None
    storage.write_artifact("original", b"synthetic old recording")
    submit(storage, "original-recording", recordings=(Recording(CONVERSATION, "original", START),))
    assert storage.read(DEPLOYMENT).recording(ALIAS) == (b"synthetic old recording", START)

    related = TraceRegistration(RELATED, FIRST_JOB, related=True)
    related_span = make_span(RELATED, SAME_SPAN_ID)
    pending = Batch(DEPLOYMENT, "new-recording", registrations=(related,), spans=(related_span,),
                    recordings=(Recording(CONVERSATION, "new", START + 1),))
    storage.stage(pending)
    with pytest.raises(MissingArtifact):
        storage.publish(DEPLOYMENT, pending.batch_id)
    view = storage.read(DEPLOYMENT)
    assert view.recording(ALIAS) == (b"synthetic old recording", START)
    assert view.link(RELATED) is None
    assert view.query(calls()).total_count == 1
    storage.write_artifact("new", b"synthetic replacement")
    assert storage.read(DEPLOYMENT).recording(ALIAS) == (b"synthetic old recording", START)
    storage.publish(DEPLOYMENT, pending.batch_id)
    view = storage.read(DEPLOYMENT)
    assert view.recording(ALIAS) == (b"synthetic replacement", START + 1)
    assert view.query(calls()).total_count == 1  # The related trace joined the same call.
    assert view.trace(RELATED.trace_id).spans == (related_span,)
    retry = submit(storage, "old-audio-retry", recordings=(Recording(CONVERSATION, "original", START),))
    assert retry.duplicates == 1
    assert storage.read(DEPLOYMENT).recording(ALIAS) == (b"synthetic replacement", START + 1)
    storage.drop_artifact("new")  # Simulate a missing referenced file, not a call with no recording.
    with pytest.raises(MissingArtifact):
        storage.read(DEPLOYMENT).recording(ALIAS)


def test_delete_hides_before_cleanup_resumes_and_blocks_late_uploads(storage):
    room = "RM_support_test"
    first_job = livekit_report_job_id({"job_id": FIRST_JOB, "room_id": room})
    call = add_call(storage, job=first_job, alias=ALIAS)
    other_deployment = TraceKey("other", CONVERSATION.trace_id)
    other = add_call(storage, other_deployment)
    submit(
        storage, "related", registrations=(TraceRegistration(RELATED, FIRST_JOB, related=True),),
        spans=(make_span(RELATED, SAME_SPAN_ID),),
    )
    storage.write_artifact("published", b"synthetic recording")
    submit(storage, "recording", recordings=(Recording(CONVERSATION, "published", START),))
    storage.write_artifact("queued", b"synthetic pending recording")
    pending = Batch(DEPLOYMENT, "pending", recordings=(Recording(CONVERSATION, "queued", START + 1),))
    storage.stage(pending)
    racing_trace = TraceKey(DEPLOYMENT, "4" * 32)
    racing = Batch(
        DEPLOYMENT, "racing", registrations=(TraceRegistration(racing_trace, FIRST_JOB, related=True),),
        spans=(make_span(racing_trace, SAME_SPAN_ID),),
    )
    storage.stage(racing)
    assert storage.read(DEPLOYMENT).query(calls()).total_count == 1
    page = storage.read(DEPLOYMENT).call_spans(call.call_id, limit=1)
    assert page.total_count == 2 and page.next_cursor is not None

    assert storage.hide_call(DEPLOYMENT, call.call_id) == "pending"
    hidden = storage.read(DEPLOYMENT)
    assert hidden.trace(ALIAS) is None and hidden.recording(ALIAS) is None
    assert hidden.trace(RELATED.trace_id) is None
    assert hidden.query(calls()).total_count == 0
    assert storage.queue_recording("late-recording", pending.recordings[0]) == "rejected"
    assert not storage.is_pending(DEPLOYMENT, "late-recording")
    with pytest.raises(StaleCursor):
        hidden.call_spans(call.call_id, limit=1, cursor=page.next_cursor)
    assert storage.publish(DEPLOYMENT, racing.batch_id).rejected == 1
    assert storage.read(DEPLOYMENT).link(racing_trace) is None
    assert storage.purge_evidence(DEPLOYMENT, call.call_id) == "pending"
    assert storage.artifact_exists("published") and storage.artifact_exists("queued")
    assert storage.purge_artifacts(DEPLOYMENT, call.call_id) == "complete"
    assert not storage.artifact_exists("published") and not storage.artifact_exists("queued")
    assert not storage.has_evidence(CONVERSATION) and not storage.has_evidence(RELATED)
    assert not storage.is_pending(DEPLOYMENT, pending.batch_id)
    assert storage.hide_call(DEPLOYMENT, call.call_id) == "complete"

    for trace, registrations in (
        (CONVERSATION, ()), (RELATED, ()),
        (racing_trace, (TraceRegistration(racing_trace, FIRST_JOB),)),
    ):
        receipt = submit(
            storage, f"late-{trace.trace_id}", registrations=registrations,
            spans=(make_span(trace, SAME_SPAN_ID),),
        )
        assert receipt.rejected == 1
        assert storage.read(DEPLOYMENT).link(trace) is None
    assert storage.read("other").trace(other.session_id) is not None

    next_job = livekit_report_job_id({"job_id": NEXT_JOB, "room_id": room})
    new = add_call(storage, NEXT_CONVERSATION, job=next_job)
    assert new.call_id != call.call_id
    assert storage.read(DEPLOYMENT).query(calls()).total_count == 1
    assert storage.read(DEPLOYMENT).trace(ALIAS) is None
