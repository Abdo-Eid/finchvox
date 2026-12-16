"""Labels: names the agent gives its calls, from the deployment, the program, the call or the step."""

from finchvox import labels as label_rules
from tests.test_analysis_records import (
    PREFIX,
    WINDOW,
    analysis_client,
    ready_catalog,
    span,
    upload_trace,
)

SECOND = 1_000_000_000


def label(key, value):
    return (f"{label_rules.PREFIX}{key}", {"string_value": value})


def deployed(row, environment):
    """The span as a worker started with OTEL_RESOURCE_ATTRIBUTES=finchvox.label.environment=... sends it."""
    row["resource"] = {"attributes": [
        {"key": "service.name", "value": {"string_value": "voice"}},
        {"key": f"{label_rules.PREFIX}environment", "value": {"string_value": environment}},
    ]}
    return row


def call(session_id, client, *, prompt, extra=()):
    """One call whose every step carries the program's prompt_version, as metadata stamps it."""
    program = [label("prompt_version", prompt)]
    spans = [
        deployed(span("agent_session", "root", 0, None, program), "staging"),
        deployed(span("user_turn", "u1", SECOND, "root", program), "staging"),
        deployed(span("agent_turn", "a1", 2 * SECOND, "root", [*program, ("lk.e2e_latency", {"double_value": 1.0})]),
                 "staging"),
        *extra,
    ]
    assert upload_trace(client, session_id, *spans).is_success


def ask(client, dataset, **request):
    response = client.post(f"{PREFIX}/query", json={"dataset": dataset, **WINDOW, **request})
    assert response.status_code == 200, response.text
    return response.json()


def test_every_scope_reaches_every_dataset(tmp_path):
    tool = deployed(span("function_tool", "tool", 3 * SECOND, "a1", [
        label("prompt_version", "3"),
        label("variant", "b"),  # Set once, during the call: it labels the whole call.
        label("Region", "cairo"),  # Not a valid key: dropped and counted.
    ]), "staging")
    tool["events"] = [{"name": "finchvox.measurement", "time_unix_nano": str(3 * SECOND), "attributes": [
        {"key": "finchvox.measurement.name", "value": {"string_value": "booking_confirmed"}},
        {"key": "finchvox.measurement.value", "value": {"int_value": "1"}},
        {"key": f"{label_rules.PREFIX}environment", "value": {"string_value": "kitchen-test"}},
    ]}]
    with analysis_client(tmp_path) as client:
        call("labelled", client, prompt="3", extra=[tool])
        status = ready_catalog(client)["index"]
        assert status["labels_dropped"] == 1

        expected = {"environment": "staging", "prompt_version": "3", "variant": "b"}
        [row] = ask(client, "calls")["rows"]
        assert row["labels"] == expected
        turns = ask(client, "turns")["rows"]
        assert [turn["labels"] for turn in turns] == [expected, expected]
        assert {span_row["span_id"]: span_row["labels"] for span_row in ask(client, "spans")["rows"]}["root"] == expected
        # The event's own label wins over the deployment's; the call's labels come along.
        [measurement] = ask(client, "measurements")["rows"]
        assert measurement["labels"] == {**expected, "environment": "kitchen-test"}


def test_conflicting_values_label_only_the_steps_that_set_them(tmp_path):
    with analysis_client(tmp_path) as client:
        call("conflict", client, prompt="3", extra=[
            span("function_tool", "t1", 3 * SECOND, "a1", [label("region", "cairo")]),
            span("function_tool", "t2", 4 * SECOND, "a1", [label("region", "giza")]),
        ])
        ready_catalog(client)
        [row] = ask(client, "calls")["rows"]
        assert "region" not in row["labels"]  # Two values: no call-level answer rather than a wrong one.
        by_span = {span_row["span_id"]: span_row["labels"].get("region") for span_row in ask(client, "spans")["rows"]}
        assert (by_span["t1"], by_span["t2"], by_span["root"]) == ("cairo", "giza", None)


def test_group_by_a_label_with_calls_active_per_group(tmp_path):
    with analysis_client(tmp_path) as client:
        call("old-prompt", client, prompt="3")
        call("new-prompt", client, prompt="4")
        ready_catalog(client)
        result = ask(client, "turns", filters=[{"field": "role", "op": "eq", "value": "agent"}],
                     group_by=["labels.prompt_version"], totals=True,
                     metrics=[{"function": "p50", "field": "reply_latency_ms"}])
        assert [(group["values"], group["coverage"]) for group in result["groups"]] == [
            ({"labels.prompt_version": "3"}, {"calls_with_rows": 1, "calls_active": 1}),
            ({"labels.prompt_version": "4"}, {"calls_with_rows": 1, "calls_active": 1}),
        ]
        calls = ask(client, "calls", filters=[{"field": "labels.prompt_version", "op": "eq", "value": "4"}])
        assert [row["session_id"] for row in calls["rows"]] == ["new-prompt"]


def booking(span_id, start, branch):
    """A tool step with a booking whose branch label is set on the event only."""
    tool = span("function_tool", span_id, start, "a1", [])
    tool["events"] = [{"name": "finchvox.measurement", "time_unix_nano": str(start), "attributes": [
        {"key": "finchvox.measurement.name", "value": {"string_value": "booking_confirmed"}},
        {"key": "finchvox.measurement.value", "value": {"int_value": "1"}},
        {"key": f"{label_rules.PREFIX}branch", "value": {"string_value": branch}},
    ]}]
    return tool


def test_a_group_the_calls_do_not_carry_has_no_calls_active(tmp_path):
    """A label set only on an event can't count a group's calls, so the answer says so instead of 0."""
    with analysis_client(tmp_path) as client:
        call("booked", client, prompt="3", extra=[booking("t1", 3 * SECOND, "nasr_city")])
        call("not-booked", client, prompt="3")
        # The call says one branch, the event another: the event's group has no calls of its own.
        call("moved", client, prompt="3", extra=[
            span("function_tool", "t2", 3 * SECOND, "a1", [label("branch", "maadi")]),
            booking("t3", 4 * SECOND, "zamalek"),
        ])
        ready_catalog(client)
        result = ask(client, "measurements", group_by=["labels.branch"], totals=True,
                     metrics=[{"function": "count", "name": "bookings"}])
        assert {group["values"]["labels.branch"]: group["coverage"] for group in result["groups"]} == {
            "nasr_city": {"calls_with_rows": 1, "calls_active": None},
            "zamalek": {"calls_with_rows": 1, "calls_active": None},
        }
        assert result["totals"]["coverage"] == {"calls_with_rows": 2, "calls_active": 3}


def test_the_rules_check_shape_not_content():
    """Finchvox doesn't inspect label values: what the agent sends is its own choice."""
    found, dropped = label_rules.extract({
        f"{label_rules.PREFIX}prompt_version": "20261216",  # A date-style version is kept.
        f"{label_rules.PREFIX}commit": 8734921,  # A short commit hash that happens to be all digits.
        f"{label_rules.PREFIX}canary": True,
        f"{label_rules.PREFIX}{'k' * 33}": "x",  # Key longer than 32 characters.
        f"{label_rules.PREFIX}note": "x" * 65,  # Value longer than 64 characters.
        f"{label_rules.PREFIX}weights": [1, 2],  # Not text, a whole number or true/false.
        "service.version": "r42",  # Not a label: no prefix.
    })
    assert found == {"canary": "true", "commit": "8734921", "prompt_version": "20261216"}
    assert dropped == ["k" * 33, "note", "weights"]
