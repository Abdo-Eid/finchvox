"""Six invented calls on two releases, asked through the HTTP API and the CLI with one content key.

The calls cover what the questions have to tell apart: measured, estimated and
untimed replies, a cut-off reply and an abandoned draft, two models with token
counts, an order tool that fails once and then succeeds, and a call whose
shutdown arrives as a separate trace (7 traces, 6 calls).
"""

import json
import os
import socket
import subprocess
import sys
import threading
import time

import pytest
import uvicorn
from opentelemetry.proto.collector.trace.v1.trace_service_pb2 import (
    ExportTraceServiceRequest,
)
from opentelemetry.proto.common.v1.common_pb2 import AnyValue, KeyValue

from finchvox.analysis_types import format_timestamp
from finchvox.server import UnifiedServer
from tests.auth_helpers import OPERATOR, http_client

SECOND = 1_000_000_000
BASE = 1_797_000_000 * SECOND
WINDOW = {"from": format_timestamp(BASE), "to": format_timestamp(BASE + 3600 * SECOND)}
HEARD = [
    {"field": "role", "op": "eq", "value": "agent"},
    {"field": "status", "op": "eq", "value": "spoken"},
    {"field": "has_text", "op": "eq", "value": True},
    {"field": "after_caller_spoke", "op": "eq", "value": True},
]
# The question the build plan set as "done": per release, with a total row and coverage.
DONE_WHEN = {
    "dataset": "turns", **WINDOW, "filters": HEARD, "group_by": ["service_version"], "totals": True,
    "metrics": [
        {"function": "count", "name": "heard"},
        {"function": "p95", "field": "reply_latency_ms"},
        {"function": "share", "field": "reply_latency_ms", "op": "gt", "value": 3000, "name": "over_3s"},
        {"function": "slowest", "field": "reply_latency_ms", "n": 3},
    ],
}


def attribute(key, **value):
    return KeyValue(key=key, value=AnyValue(**value))


def caller(text):
    return "user_turn", [attribute("lk.pii.user_transcript", string_value=text)]


def agent(text, seconds=None, *, played=None, source=None):
    """An agent turn; played is set for a turn LiveKit marked interrupted (0 means a dropped draft)."""
    attributes = [attribute("lk.pii.response.text", string_value=text)]
    if seconds is not None:
        attributes.append(attribute("lk.e2e_latency", double_value=seconds))
    if played is not None:
        attributes += [attribute("lk.interrupted", bool_value=True), attribute("lk.playout.position", double_value=played)]
    if source:
        attributes.append(attribute("lk.interruption.source", string_value=source))
    return "agent_turn", attributes


def call(index, release, turns, *, models=(), tools=(), shutdown=False):
    """One call's uploads: its conversation trace, then a shutdown trace if it has one."""
    start, job = BASE + index * 60 * SECOND, f"AJ_proof_{index}"

    def batch(trace_id):
        request = ExportTraceServiceRequest()
        resource = request.resource_spans.add()
        resource.resource.attributes.extend([
            attribute("service.name", string_value="kebab-voice"), attribute("service.version", string_value=release),
        ])
        return request, resource.scope_spans.add().spans, bytes([index, trace_id]) * 8

    conversation, spans, trace_id = batch(0)
    root = bytes([index, 0]) * 4
    spans.add(trace_id=trace_id, span_id=root, name="agent_session", start_time_unix_nano=start,
              end_time_unix_nano=start + 30 * SECOND, attributes=[attribute("job_id", string_value=job)])
    first_agent = None
    for position, (name, attributes) in enumerate(turns, start=1):
        span_id = bytes([index, position]) * 4
        first_agent = first_agent or (span_id if name == "agent_turn" else None)
        spans.add(trace_id=trace_id, span_id=span_id, parent_span_id=root, name=name, attributes=attributes,
                  start_time_unix_nano=start + position * SECOND, end_time_unix_nano=start + position * SECOND + 1)
    steps = [("llm_request", [attribute("gen_ai.request.model", string_value=model),
                              attribute("gen_ai.usage.input_tokens", int_value=tokens_in),
                              attribute("gen_ai.usage.output_tokens", int_value=tokens_out)])
             for model, tokens_in, tokens_out in models]
    steps += [("function_tool", [attribute("lk.function_tool.name", string_value=tool),
                                 attribute("lk.function_tool.is_error", bool_value=failed)])
              for tool, failed in tools]
    for offset, (name, attributes) in enumerate(steps, start=1):
        spans.add(trace_id=trace_id, span_id=bytes([index, 100 + offset]) * 4, parent_span_id=first_agent,
                  name=name, attributes=attributes,
                  start_time_unix_nano=start + SECOND + offset, end_time_unix_nano=start + SECOND + offset + 1)
    payloads = [conversation.SerializeToString()]
    if shutdown:
        request, spans, trace_id = batch(1)
        spans.add(trace_id=trace_id, span_id=bytes([index, 200]) * 4, name="job_shutdown",
                  start_time_unix_nano=start + 40 * SECOND, end_time_unix_nano=start + 41 * SECOND,
                  attributes=[attribute("lk.job_id", string_value=job)])
        payloads.append(request.SerializeToString())
    return payloads


def restarted_report(index):
    """Call 3's session report: the reply LiveKit didn't time started 2.5 s after the caller stopped."""
    seconds = (BASE + index * 60 * SECOND) // SECOND

    def message(role, text, created, **metrics):
        return {"type": "message", "role": role, "content": [text], "created_at": seconds + created, "metrics": metrics}

    return {"job_id": f"AJ_proof_{index}", "chat_history": {"items": [
        message("user", "Hello", 1.2, stopped_speaking_at=seconds + 1.0),
        message("assistant", "Welcome back", 2.1, e2e_latency=1.0, started_speaking_at=seconds + 2.5),
        message("user", "One wrap", 3.2, stopped_speaking_at=seconds + 3.0),
        message("assistant", "Got it", 4.1, started_speaking_at=seconds + 5.5),
    ]}}


CALLS = [
    call(1, "r41", [caller("One chicken"), agent("Anything else?", 1.2), caller("That's all"), agent("Done", 3.4)],
         models=[("model-a", 100, 20)], tools=[("place_order", True), ("place_order", False)]),
    call(2, "r41", [caller("Hi"), agent("Welcome", 0.8), caller("Wait"),
                    agent("Your order is", 2.0, played=1.2, source="user")],  # Cut off: timed, not heard in full.
         models=[("model-a", 80, 10)]),
    call(3, "r41", [caller("Hello"), agent("Welcome back", 1.0), caller("One wrap"), agent("Got it")],
         models=[("model-b", 60, 15)]),
    call(4, "r42", [caller("Hi"), agent("Draft", played=0.0), agent("Hello there", 0.9)],  # A dropped draft.
         models=[("model-b", 50, 12)], shutdown=True),
    call(5, "r42", [caller("Two wraps"), agent("Coming up", 2.0)],
         models=[("model-b", 70, 18)], tools=[("place_order", False)]),
    call(6, "r42", [caller("A drink"), agent("Sure", 4.2)], models=[("model-a", 90, 25)]),
]


@pytest.fixture(scope="module")
def proof(tmp_path_factory):
    """A listening server holding the six calls, and a content key for it."""
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    server = UnifiedServer(data_dir=tmp_path_factory.mktemp("proof"), port=port)
    listener = uvicorn.Server(uvicorn.Config(server.app, host="127.0.0.1", port=port, log_level="warning"))
    thread = threading.Thread(target=listener.run, daemon=True)
    thread.start()
    deadline = time.monotonic() + 10
    while not listener.started and time.monotonic() < deadline:
        time.sleep(0.05)
    assert listener.started
    url = f"http://127.0.0.1:{port}"
    with http_client(server, base_url=url) as uploader:
        for payloads in CALLS:
            for payload in payloads:
                response = uploader.post("/ingest/livekit/observability/traces/otlp/v0", content=payload,
                                         headers=uploader.upload)
                assert response.status_code == 200, response.text
        report = uploader.post("/ingest/v1/livekit/session-report", headers=uploader.upload, files={
            "report": ("report.json", json.dumps(restarted_report(3)), "application/json"),
        })
        assert report.status_code == 202
    _, key = server.accounts.issue_assistant_key(OPERATOR, "Test content client", "content_key")
    with http_client(server, base_url=url, credential=None) as client:
        client.headers["Authorization"] = f"Bearer {key}"
        client.cookies.clear()  # Only the key, as an analyst agent would call.

        def ask(**request):
            response = client.post("/api/v1/query", json=request)
            assert response.status_code == 200, (request, response.text)
            return response.json()

        deadline = time.monotonic() + 10
        while ask(dataset="turns", **WINDOW, filters=[{"field": "estimated_reply_latency_ms", "op": "not_null"}],
                  metrics=[{"function": "count"}])["groups"][0]["metrics"]["count"] < 1:
            assert time.monotonic() < deadline, "The report's estimate never reached the analysis tables"
            time.sleep(0.05)
        client.ask = ask
        client.url, client.key = url, key
        yield client
    listener.should_exit = True
    thread.join(timeout=10)


def values(groups, metric):
    return {group["values"]["service_version"]: group["metrics"][metric] for group in groups}


def test_the_done_when_question(proof):
    result = proof.ask(**DONE_WHEN)
    r41, r42 = result["groups"]
    assert values(result["groups"], "heard") == {"r41": 5, "r42": 3}
    # quantile_disc gives a real reply: 3.4 s and 4.2 s happened, nothing was interpolated.
    assert values(result["groups"], "p95_reply_latency_ms") == {
        "r41": {"value": 3400, "measured": 4, "of": 5},
        "r42": {"value": 4200, "measured": 3, "of": 3},
    }
    assert values(result["groups"], "over_3s") == {
        "r41": {"share": 0.25, "matching": 1, "of": 4},  # Out of the 4 timed replies; "Got it" wasn't timed.
        "r42": {"share": 1 / 3, "matching": 1, "of": 3},
    }
    assert [example["value"] for example in r41["metrics"]["slowest_reply_latency_ms"]] == [3400, 1200, 1000]
    assert [example["value"] for example in r42["metrics"]["slowest_reply_latency_ms"]] == [4200, 2000, 900]
    assert r41["coverage"] == r42["coverage"] == {"calls_with_rows": 3, "calls_active": 3}
    totals = result["totals"]
    assert totals["metrics"]["heard"] == 8
    assert totals["metrics"]["over_3s"] == {"share": 2 / 7, "matching": 2, "of": 7}
    # Seven traces arrived, but they are six calls.
    assert totals["coverage"] == result["coverage"] == {"calls_active": 6, "calls_with_rows": 6}
    traces = proof.ask(dataset="calls", **WINDOW, metrics=[{"function": "count"},
                                                           {"function": "sum", "field": "trace_count"}])
    assert traces["groups"][0]["metrics"] == {"count": 6, "sum_trace_count": {"value": 7, "measured": 6, "of": 6}}


def test_every_slowest_link_opens_its_turn(proof):
    result = proof.ask(**DONE_WHEN)
    examples = [example for group in result["groups"] for example in group["metrics"]["slowest_reply_latency_ms"]]
    for example in examples:
        assert example["url"] == f"/sessions/{example['session_id']}#trace?span={example['span_id']}"
        detail = proof.get(f"/api/v1/sessions/{example['session_id']}/spans/{example['span_id']}")
        assert detail.status_code == 200, detail.text
        detail = detail.json()
        assert detail["span"]["name"] == "agent_turn"
        assert detail["turn"]["timings"]["reply_latency_ms"] == example["value"]


def test_untimed_replies_are_estimated_apart(proof):
    [group] = proof.ask(dataset="turns", **WINDOW, filters=[*HEARD, {"field": "reply_latency_ms", "op": "is_null"}],
                        metrics=[{"function": "count"}, {"function": "max", "field": "estimated_reply_latency_ms"}])[
        "groups"]
    assert group["metrics"]["count"] == 1
    assert round(group["metrics"]["max_estimated_reply_latency_ms"]["value"]) == 2500


def test_tokens_by_model_and_release(proof):
    result = proof.ask(dataset="spans", **WINDOW, filters=[{"field": "category", "op": "eq", "value": "llm"}],
                       group_by=["request_model", "service_version"], metrics=[
                           {"function": "count", "name": "requests"},
                           {"function": "sum", "field": "input_tokens"},
                           {"function": "sum", "field": "output_tokens"},
                       ])
    assert [
        (tuple(group["values"].values()),
         (group["metrics"]["requests"], group["metrics"]["sum_input_tokens"]["value"],
          group["metrics"]["sum_output_tokens"]["value"]))
        for group in result["groups"]
    ] == [
        (("model-a", "r41"), (2, 180, 30)),
        (("model-a", "r42"), (1, 90, 25)),
        (("model-b", "r41"), (1, 60, 15)),
        (("model-b", "r42"), (2, 120, 30)),
    ]


def test_order_tool_outcomes_by_release(proof):
    result = proof.ask(dataset="spans", **WINDOW, filters=[{"field": "tool_name", "op": "eq", "value": "place_order"}],
                       group_by=["service_version", "is_error"], metrics=[{"function": "count"}])
    assert [(tuple(group["values"].values()), group["metrics"]["count"]) for group in result["groups"]] == [
        (("r41", False), 1), (("r41", True), 1), (("r42", False), 1),
    ]


def test_interruptions_per_call_by_release(proof):
    result = proof.ask(dataset="turns", **WINDOW, filters=[{"field": "role", "op": "eq", "value": "agent"}],
                       group_by=["service_version"], metrics=[
                           {"function": "share", "field": "status", "op": "eq", "value": "partly_played",
                            "name": "cut_off"},
                           {"function": "share", "field": "status", "op": "eq", "value": "abandoned",
                            "name": "dropped"},
                       ])
    per_call = {group["values"]["service_version"]: (group["metrics"]["cut_off"]["matching"],
                                                     group["metrics"]["dropped"]["matching"],
                                                     group["coverage"]["calls_active"])
                for group in result["groups"]}
    # Cut off: one reply in 3 calls on r41; a dropped draft is not an interruption the caller heard.
    assert per_call == {"r41": (1, 0, 3), "r42": (0, 1, 3)}


def run_cli(proof, *args, stdin=None):
    result = subprocess.run(
        [sys.executable, "-m", "finchvox", *args, "--url", proof.url], input=stdin, capture_output=True, text=True,
        timeout=60, check=False, env={**os.environ, "FINCHVOX_API_KEY": proof.key},
    )
    assert result.returncode == 0, result.stderr
    return json.loads(result.stdout)


def test_the_cli_gives_the_same_answer_and_follows_a_link(proof):
    answer = run_cli(proof, "query", "-", stdin=json.dumps(DONE_WHEN))
    assert answer == proof.ask(**DONE_WHEN)
    [first, *_] = answer["totals"]["metrics"]["slowest_reply_latency_ms"]
    detail = run_cli(proof, "span", first["session_id"], first["span_id"])
    assert detail["turn"]["timings"]["reply_latency_ms"] == first["value"] == 4200
    catalog = run_cli(proof, "catalog", "--dataset", "turns")
    assert catalog["version"] == 3
    assert list(catalog["datasets"]) == ["turns"]
