"""Run the same call-identity cases against each catalog implementation."""

import pytest

from finchvox.call_catalog import CallMatchConflict, TraceKey
from finchvox.collector.livekit_reports import livekit_report_job_id
from finchvox.duckdb_catalog import DuckDBCallCatalog
from tests.call_catalog_fake import InMemoryCallCatalog

DEPLOYMENT = "test"
CONVERSATION = TraceKey(DEPLOYMENT, "1" * 32)
RELATED = TraceKey(DEPLOYMENT, "2" * 32)
NEXT_CONVERSATION = TraceKey(DEPLOYMENT, "3" * 32)
NEXT_RELATED = TraceKey(DEPLOYMENT, "4" * 32)
FIRST_JOB = "AJ_order"
NEXT_JOB = "AJ_booking"


@pytest.fixture(params=["memory", "duckdb"])
def catalog(request, tmp_path):
    if request.param == "memory":
        yield InMemoryCallCatalog()
    else:
        duckdb = pytest.importorskip("duckdb")
        with duckdb.connect(tmp_path / "evidence.duckdb") as db:
            yield DuckDBCallCatalog(db)


def test_related_trace_can_arrive_before_the_conversation(catalog):
    assert catalog.link_related_trace(RELATED, job_id=FIRST_JOB) is None
    assert catalog.replay_trace(DEPLOYMENT, RELATED.trace_id) is None

    primary = catalog.register_conversation(CONVERSATION, job_id=FIRST_JOB)
    related = catalog.link_related_trace(RELATED, job_id=FIRST_JOB)

    assert related is not None and related.call_id == primary.call_id
    assert catalog.call_traces(DEPLOYMENT, primary.call_id) == {CONVERSATION, RELATED}
    assert catalog.replay_trace(DEPLOYMENT, primary.session_id) == CONVERSATION
    assert catalog.replay_trace(DEPLOYMENT, related.session_id) == RELATED


def test_retry_and_later_batches_preserve_the_call_and_replay_id(catalog):
    primary = catalog.register_conversation(CONVERSATION, job_id=FIRST_JOB)
    related = catalog.link_related_trace(RELATED, job_id=FIRST_JOB)

    assert catalog.register_conversation(CONVERSATION, job_id=FIRST_JOB) == primary
    assert catalog.link_related_trace(CONVERSATION) == primary
    assert related is not None
    assert catalog.link_related_trace(RELATED) == related
    assert catalog.link_related_trace(RELATED, job_id=FIRST_JOB) == related
    assert catalog.call_traces(DEPLOYMENT, primary.call_id) == {CONVERSATION, RELATED}


@pytest.mark.parametrize("room_id", ["RM_support_test", None], ids=["same-room", "no-room"])
def test_different_jobs_start_separate_calls(catalog, room_id):
    first_job = livekit_report_job_id({"job_id": FIRST_JOB, "room_id": room_id})
    next_job = livekit_report_job_id({"job_id": NEXT_JOB, "room_id": room_id})
    first = catalog.register_conversation(CONVERSATION, job_id=first_job)
    second = catalog.register_conversation(NEXT_CONVERSATION, job_id=next_job)

    assert first.call_id != second.call_id
    related = catalog.link_related_trace(NEXT_RELATED, job_id=next_job)
    assert related is not None and related.call_id == second.call_id
    assert catalog.call_traces(DEPLOYMENT, first.call_id) == {CONVERSATION}
    assert catalog.call_traces(DEPLOYMENT, second.call_id) == {NEXT_CONVERSATION, NEXT_RELATED}


def test_no_reliable_continuation_leaves_a_related_trace_unattached(catalog):
    primary = catalog.register_conversation(CONVERSATION, job_id=FIRST_JOB)
    job_id = livekit_report_job_id({"room_id": "RM_support_test", "room": "support-test"})

    assert catalog.link_related_trace(RELATED, job_id=job_id) is None
    assert catalog.call_traces(DEPLOYMENT, primary.call_id) == {CONVERSATION}
    assert catalog.replay_trace(DEPLOYMENT, RELATED.trace_id) is None


def test_confirmed_continuation_links_a_new_job_without_rewriting_replay_ids(catalog):
    primary = catalog.register_conversation(CONVERSATION, job_id=FIRST_JOB)
    continuation = catalog.register_conversation(
        NEXT_CONVERSATION, job_id=NEXT_JOB, continues_call_id=primary.call_id,
    )
    related = catalog.link_related_trace(NEXT_RELATED, job_id=NEXT_JOB)

    assert continuation.call_id == primary.call_id
    assert related is not None and related.call_id == primary.call_id
    assert catalog.call_traces(DEPLOYMENT, primary.call_id) == {
        CONVERSATION, NEXT_CONVERSATION, NEXT_RELATED,
    }
    assert catalog.replay_trace(DEPLOYMENT, primary.session_id) == CONVERSATION
    assert catalog.replay_trace(DEPLOYMENT, continuation.session_id) == NEXT_CONVERSATION


def test_conflicting_job_for_a_known_trace_never_moves_evidence(catalog):
    first = catalog.register_conversation(CONVERSATION, job_id=FIRST_JOB)
    second = catalog.register_conversation(NEXT_CONVERSATION, job_id=NEXT_JOB)
    related = catalog.link_related_trace(RELATED, job_id=FIRST_JOB)
    assert related is not None

    with pytest.raises(CallMatchConflict):
        catalog.link_related_trace(RELATED, job_id=NEXT_JOB)

    assert catalog.call_traces(DEPLOYMENT, first.call_id) == {CONVERSATION, RELATED}
    assert catalog.call_traces(DEPLOYMENT, second.call_id) == {NEXT_CONVERSATION}
    assert catalog.replay_trace(DEPLOYMENT, related.session_id) == RELATED


def test_two_conversation_traces_claiming_one_job_stop_job_only_matching(catalog):
    primary = catalog.register_conversation(CONVERSATION, job_id=FIRST_JOB)
    related = catalog.link_related_trace(RELATED, job_id=FIRST_JOB)
    assert related is not None

    with pytest.raises(CallMatchConflict):
        catalog.register_conversation(NEXT_CONVERSATION, job_id=FIRST_JOB)

    assert catalog.register_conversation(CONVERSATION, job_id=FIRST_JOB) == primary
    assert catalog.link_related_trace(RELATED, job_id=FIRST_JOB) == related
    assert catalog.link_related_trace(NEXT_RELATED, job_id=FIRST_JOB) is None
    assert catalog.replay_trace(DEPLOYMENT, NEXT_CONVERSATION.trace_id) is None
    assert catalog.call_traces(DEPLOYMENT, primary.call_id) == {CONVERSATION, RELATED}


def test_legacy_replay_alias_does_not_change_when_job_correlation_arrives(catalog):
    legacy = catalog.register_conversation(CONVERSATION, session_id="saved-before-cutover")
    assert catalog.link_related_trace(RELATED, job_id=FIRST_JOB) is None

    enriched = catalog.register_conversation(CONVERSATION, job_id=FIRST_JOB)
    related = catalog.link_related_trace(RELATED, job_id=FIRST_JOB)

    assert enriched.call_id == legacy.call_id
    assert enriched.session_id == legacy.session_id == "saved-before-cutover"
    assert related is not None and related.call_id == legacy.call_id
    assert catalog.replay_trace(DEPLOYMENT, legacy.session_id) == CONVERSATION


def test_known_legacy_trace_conflicts_with_a_job_claimed_by_another_call(catalog):
    legacy = catalog.register_conversation(CONVERSATION, session_id="saved-before-cutover")
    second = catalog.register_conversation(NEXT_CONVERSATION, job_id=NEXT_JOB)

    with pytest.raises(CallMatchConflict):
        catalog.link_related_trace(CONVERSATION, job_id=NEXT_JOB)

    assert catalog.call_traces(DEPLOYMENT, legacy.call_id) == {CONVERSATION}
    assert catalog.call_traces(DEPLOYMENT, second.call_id) == {NEXT_CONVERSATION}
    assert catalog.replay_trace(DEPLOYMENT, legacy.session_id) == CONVERSATION


def test_job_lookup_and_replay_stay_inside_the_deployment(catalog):
    first = catalog.register_conversation(CONVERSATION, job_id=FIRST_JOB)
    other_deployment = "separate-test"
    overlapping_trace = TraceKey(other_deployment, CONVERSATION.trace_id)
    other_related = TraceKey(other_deployment, RELATED.trace_id)

    assert catalog.link_related_trace(other_related, job_id=FIRST_JOB) is None
    with pytest.raises(CallMatchConflict):
        catalog.register_conversation(
            overlapping_trace, job_id=FIRST_JOB, continues_call_id=first.call_id,
        )

    second = catalog.register_conversation(overlapping_trace, job_id=FIRST_JOB)
    assert first.call_id != second.call_id
    assert first.session_id != second.session_id
    assert catalog.replay_trace(other_deployment, first.session_id) is None
    assert catalog.replay_trace(DEPLOYMENT, first.session_id) == CONVERSATION
    assert catalog.replay_trace(other_deployment, second.session_id) == overlapping_trace
    assert catalog.call_traces(other_deployment, first.call_id) == set()
