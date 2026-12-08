"""A client can read turn timings and cite the trace without the full trace."""

import json
import time

import pytest
from fastapi.testclient import TestClient

from finchvox.server import UnifiedServer

SPANS = "/api/v1/sessions/example/spans"


def span(name, span_id, start_ms, duration_ms, parent="", **attributes):
    origin = 1_790_000_000_000_000_000
    return {
        "name": name,
        "span_id_hex": span_id,
        "parent_span_id_hex": parent,
        "start_time_unix_nano": str(origin + start_ms * 1_000_000),
        "end_time_unix_nano": str(origin + (start_ms + duration_ms) * 1_000_000),
        "attributes": [
            {
                "key": key.replace("__", "."),
                "value": {
                    "string_value" if isinstance(value, str) else "double_value": value,
                },
            }
            for key, value in attributes.items()
        ],
    }


@pytest.fixture
def make_client(tmp_path, request):
    def start(*spans):
        session = tmp_path / "sessions" / "example"
        session.mkdir(parents=True)
        (session / "trace_example.jsonl").write_text(
            "".join(json.dumps(item) + "\n" for item in spans), encoding="utf-8"
        )
        server = UnifiedServer(data_dir=tmp_path)
        client = TestClient(server.app)
        client.__enter__()
        request.addfinalizer(lambda: client.__exit__(None, None, None))
        deadline = time.monotonic() + 8
        while not server.analysis.ready:
            assert time.monotonic() < deadline, "Analysis did not become ready"
            time.sleep(0.02)
        return client

    return start


def test_turn_returns_timing_and_only_its_own_relevant_steps(make_client):
    client = make_client(
        span("agent_session", "root", 0, 10000),
        span(
            "agent_turn",
            "reply",
            1000,
            5000,
            "root",
            lk__e2e_latency=3.6,
            lk__transcription_delay=0.0,
            lk__end_of_turn_delay=0.5,
        ),
        span("llm_node", "wrapper", 1200, 3000, "reply", lk__response__ttft=2.8),
        span(
            "llm_request",
            "model",
            1200,
            2900,
            "wrapper",
            lk__response__ttft=2.8,
            lk__pii__response__text="not returned",
        ),
        span(
            "function_tool",
            "tool",
            4100,
            2,
            "reply",
            lk__pii__function_tool__arguments="not returned",
        ),
        span("tts_request", "voice", 4102, 800, "reply", lk__response__ttfb=0.21),
        span("agent_turn", "other", 1500, 4500, "root"),
        span("llm_request", "unrelated", 1600, 2000, "other", lk__response__ttft=1.0),
    )
    result = client.get(f"{SPANS}/reply")
    assert result.status_code == 200
    detail = result.json()
    evidence = detail["turn"]
    assert detail["span"]["trace_url"] == "/sessions/example#trace?span=reply"
    assert detail["span"]["relative_time_ms"] == 1000
    assert detail["span"]["duration_ms"] == 5000
    assert evidence["timings"] == {
        "reply_latency_ms": 3600,
        "transcription_delay_ms": 0,
        "end_of_turn_delay_ms": 500,
        "turn_hook_ms": None,
        "queue_wait_ms": None,
    }
    metrics = client.get("/api/sessions/example/metrics").json()
    point = metrics["user_bot_latency"]["data_points"][0]
    assert evidence["timings"]["reply_latency_ms"] == point["latency_ms"]
    assert [step["span_id"] for step in evidence["steps"]] == ["model", "tool", "voice"]
    assert evidence["step_count"] == 3
    assert evidence["steps"][0]["first_output_ms"] == 2800
    assert evidence["steps"][0]["trace_url"] == "/sessions/example#trace?span=model"
    assert evidence["steps"][1]["duration_ms"] == 2
    assert evidence["steps"][2]["first_output_ms"] == 210
    assert "not returned" not in result.text


def test_unknown_is_null_and_other_spans_have_no_turn_evidence(make_client):
    client = make_client(
        span("agent_turn", "reply", 0, 1200),
        span("llm_request", "model", 100, 1000, "reply", lk__response__ttft=-1.0),
    )
    evidence = client.get(f"{SPANS}/reply").json()["turn"]
    assert evidence["timings"]["reply_latency_ms"] is None
    assert evidence["steps"][0]["first_output_ms"] is None
    assert client.get(f"{SPANS}/model").json()["turn"] is None
    for path in ("example/spans/missing", "absent/spans/reply"):
        assert client.get(f"/api/v1/sessions/{path}").status_code == 404


def test_discovery_and_response_schema(make_client):
    client = make_client(span("agent_turn", "reply", 0, 1200))
    api = client.get("/openapi.json").json()
    route = "/api/v1/sessions/{session_id}/spans/{span_id}"
    metrics = api["paths"]["/api/sessions/{session_id}/metrics"]["get"]
    assert route in metrics["description"]
    result = api["paths"][route]["get"]["responses"]["200"]["content"]
    assert result["application/json"]["schema"]["$ref"].endswith("/SpanDetail")
    assert "/api/sessions/{session_id}/turns/{span_id}" not in api["paths"]


def test_steps_are_bounded_without_hiding_the_total(make_client):
    client = make_client(
        span("agent_turn", "reply", 0, 1000),
        *(span("function_tool", f"tool-{i}", i, 1, "reply") for i in range(52)),
    )
    evidence = client.get(f"{SPANS}/reply").json()["turn"]
    assert evidence["step_count"] == 52
    assert [step["span_id"] for step in evidence["steps"]] == [
        f"tool-{i}" for i in range(50)
    ]
