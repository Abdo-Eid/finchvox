from contextlib import closing

import pytest
from fastapi.testclient import TestClient

from finchvox.server import UnifiedServer
from tests.auth_helpers import client_for
from tests.test_conversation_audio import (
    RECORDING_START,
    opus_header,
    report_message,
    trace_span,
    upload_call,
)

URL = "/api/v1/sessions/demo/exchanges"


def step(name, span_id, start, end, *, parent="01", text=None, attrs=(), events=()):
    span = trace_span(name, span_id, start, end, parent=parent, text=text)
    span.setdefault("attributes", []).extend(
        {"key": key, "value": {kind: value}} for key, kind, value in attrs
    )
    span["events"] = list(events)
    return span


def message(role, text, start, end, **metrics):
    entry = report_message(role, text, start, end)
    entry["created_at"] = RECORDING_START + end
    entry["metrics"].update(metrics)
    return entry


def get_exchanges(client, **params):
    response = client.get(URL, params=params)
    assert response.status_code == 200, response.text
    return response.json()["exchanges"]


def test_exchanges_keep_the_evidence_separate_and_agree_with_metrics(tmp_path):
    spans = [
        trace_span("agent_session", "01", 0, 20),
        step("agent_turn", "02", 1, 2, text="Welcome"),
        step("user_turn", "03", 3, 5, text="Check my order", attrs=[
            ("lk.transcription_delay", "double_value", 0.2),
            ("lk.end_of_turn_delay", "double_value", 0.5),
        ]),
        step("agent_turn", "04", 5, 8, text="It's ready", attrs=[
            ("lk.e2e_latency", "double_value", 2.0),
            ("lk.transcription_delay", "double_value", 0.2),
            ("lk.end_of_turn_delay", "double_value", 0.5),
        ]),
        step("llm_node", "05", 5, 6, parent="04"),
        step("llm_request", "06", 5, 6, parent="05", text="Your order is ready", attrs=[
            ("lk.response.ttft", "double_value", 0.4),
        ]),
        step("tts_request", "07", 6, 7, parent="04", attrs=[
            ("lk.pii.input_text", "string_value", "It’s ready!"),
            ("lk.response.ttfb", "double_value", 0.3),
        ]),
        step("agent_speaking", "08", 6, 8, parent="04"),
        step("user_turn", "09", 10, 11, text="Thanks"),
        step("function_tool", "0a", 11, 12, parent="09", attrs=[
            ("gen_ai.tool.name", "string_value", "hang_up"),
            ("gen_ai.tool.call.id", "string_value", "tool-1"),
            ("gen_ai.tool.call.arguments", "string_value", "{}"),
            ("gen_ai.tool.call.result", "string_value", "done"),
        ]),
    ]
    report = [
        message("assistant", "Welcome", 1, 2),
        message("user", "Check my order", 3, 4),
        message("assistant", "It's ready", 6, 8),
        {"type": "function_call", "id": "tool", "call_id": "tool-1", "name": "hang_up",
         "arguments": "{}", "created_at": RECORDING_START + 11},
        {"type": "function_call_output", "call_id": "tool-1", "output": "done"},
    ]
    logs = [
        {"span_id_hex": "06", "time_unix_nano": (RECORDING_START + 10) * 10**9,
         "body": {"string_value": "late log with a saved parent"}},
        {"time_unix_nano": (RECORDING_START + 11) * 10**9,
         "body": {"string_value": "log without a span"}},
    ]
    with client_for(UnifiedServer(data_dir=tmp_path)) as client:
        upload_call(client, spans, report=report, logs=logs, audio=opus_header(2))
        greeting, reply, hangup = get_exchanges(client)
        assert [row["exchange_id"] for row in (greeting, reply, hangup)] == ["02", "03", "09"]
        assert greeting["caller"] is None
        assert reply["link_to_caller"] == "guessed from time"
        assert reply["caller"]["final_transcripts"] == ["Check my order"]
        assert reply["in_history"] is True
        assert reply["caller"]["history"][0]["content"] == "Check my order"
        assert reply["caller"]["audio_end_seconds"] == 4
        assert reply["agent_turns"][0]["audio_start_seconds"] == 6
        assert reply["drafts"][0]["text"] == "Your order is ready"
        assert reply["agent_turns"][0]["tts_requests"][0]["text"] == "It’s ready!"
        assert reply["agent_turns"][0]["status"] == "spoken"
        assert reply["timing"] == pytest.approx({
            "transcription_delay_ms": 200, "extra_end_of_turn_wait_ms": 300, "model_first_output_ms": 400,
            "first_audio_ms": 300, "other_overhead_ms": 800, "total_ms": 2000,
            "total_source": "measured",
        })
        [point] = client.get("/api/sessions/demo/metrics").json()["user_bot_latency"]["data_points"]
        assert reply["timing"]["total_ms"] == point["latency_ms"]
        assert reply["trace_url"] == "/sessions/demo#trace?span=03"
        assert reply["start_seconds"] == 3 and reply["end_seconds"] == 8
        assert reply["caller"]["history"] == [{"role": "user", "content": "Check my order", "link": "matched transcript"}]
        assert reply["logs"][0]["link"] == "saved span"
        assert hangup["logs"][0]["link"] == "guessed from time"
        assert hangup["in_history"] is False
        assert hangup["agent_turns"] == []
        [tool] = hangup["tools"]
        assert (tool["name"], tool["arguments"], tool["result"], tool["span_id"]) == ("hang_up", "{}", "done", "0a")
        assert [row["exchange_id"] for row in get_exchanges(client, from_seconds=10, to_seconds=13)] == ["09"]
        assert get_exchanges(client, exchange_id="03") == [reply]
        assert client.get(URL, params={"exchange_id": "absent"}).status_code == 404
        assert client.get(URL, params={"from_seconds": 5, "to_seconds": 4}).status_code == 422

        # A replacement changes the report evidence, but does not renumber saved turn IDs.
        upload_call(client, spans, report=report[:1])
        [updated] = get_exchanges(client, exchange_id="03")
        assert updated["trace_url"] == reply["trace_url"]
        assert updated["caller"]["history"] == []


def test_exchanges_show_six_drafts_cutoff_and_untimed_reply(tmp_path):
    spans = [
        trace_span("agent_session", "01", 0, 30),
        step("user_turn", "02", 1, 7, text="One two"),
    ]
    for index in range(4):
        turn_id, request_id = f"1{index}", f"2{index}"
        spans.extend([
            step("agent_turn", turn_id, 2 + index, 3 + index, attrs=[
                ("lk.interrupted", "bool_value", True),
            ]),
            step("llm_request", request_id, 2 + index, 3 + index, parent=turn_id),
        ])
    spans.extend([
        step("agent_turn", "14", 7, 10, text="Got it", events=[
            {"name": "preemptive_generation_discarded", "time_unix_nano": (RECORDING_START + 8) * 10**9},
        ]),
        # Cancellation completes after the event, so these two requests can overlap.
        step("llm_request", "24", 7, 9, parent="14", text="One"),
        step("llm_request", "25", 8, 9, parent="14", text="Got it"),
        step("tts_request", "26", 7, 8, parent="14", attrs=[("lk.response.ttfb", "double_value", 0.1)]),
        step("tts_request", "27", 8, 9, parent="14", attrs=[("lk.response.ttfb", "double_value", 0.22)]),
        step("user_turn", "30", 12, 14, text="Can you repeat?"),
        step("agent_turn", "31", 14, 18, text="One two", attrs=[
            ("lk.interrupted", "bool_value", True),
            ("lk.playout.position", "double_value", 0.156),
        ]),
        step("llm_request", "32", 14, 15, parent="31"),
        step("function_tool", "33", 15, 16, parent="31"),
        step("llm_request", "34", 16, 17, parent="31", text="One two"),
        step("agent_speaking", "35", 17, 18, parent="31"),
    ])
    report = [
        message("user", "One two", 1, 7),
        message("assistant", "Got it", 9, 10),
        message("user", "Can you repeat?", 12, 14),
    ]
    with client_for(UnifiedServer(data_dir=tmp_path)) as client:
        upload_call(client, spans, report=report)
        first, second = get_exchanges(client)
        assert [draft["status"] for draft in first["drafts"]] == ["abandoned"] * 5 + ["spoken"]
        assert first["dropped_drafts"] == 5
        assert "6 drafts, 1 played, 5 dropped" in first["flags"]
        assert first["drafts"][4]["drop_link"] == "guessed from time"
        assert first["drafts"][0]["missing"]["text"] == "not recorded"
        assert first["timing"]["total_source"] == "estimated"
        [estimate] = client.get("/api/sessions/demo/metrics").json()["user_bot_latency"]["estimated_data_points"]
        assert first["timing"]["total_ms"] == estimate["latency_ms"] == 2000
        assert first["timing"]["first_audio_ms"] == pytest.approx(220)
        assert first["timing"]["other_overhead_ms"] is None
        assert second["dropped_drafts"] == 0
        assert second["agent_turns"][0]["status"] == "partly_played"
        assert second["agent_turns"][0]["played_seconds"] == 0.156
        assert second["drafts"][0]["dropped"] is not True
        assert second["timing"]["total_ms"] is None
        # The summary counts dropped drafts by the same rule, including the
        # interrupted turns whose requests recorded no text.
        with closing(TestClient(client.app, base_url=client.base_url)) as timing:
            summary = timing.get("/api/v1/sessions/demo/summary", headers=client.timing).json()
        assert summary["dropped_drafts"] == first["dropped_drafts"] + second["dropped_drafts"] == 5
        assert summary["interruptions"] == 1


def test_a_caller_turn_without_words_does_not_take_the_reply(tmp_path):
    spans = [
        trace_span("agent_session", "01", 0, 20),
        step("user_turn", "02", 1, 3, text="Where is my order"),
        # LiveKit opens a turn when it hears noise, and can end it without a transcript.
        step("user_turn", "03", 4, 5),
        step("agent_turn", "04", 6, 8, text="On its way", attrs=[("lk.e2e_latency", "double_value", 1.0)]),
        step("agent_speaking", "05", 6, 8, parent="04"),
    ]
    with client_for(UnifiedServer(data_dir=tmp_path)) as client:
        upload_call(client, spans)
        question, noise = get_exchanges(client)
    assert question["exchange_id"] == "02"
    assert [turn["span_id"] for turn in question["agent_turns"]] == ["04"]
    assert question["timing"]["total_ms"] == 1000
    assert "no reply recorded as played" not in question["flags"]
    assert noise["agent_turns"] == []
    assert noise["flags"] == ["no caller transcript"]


def test_a_call_without_recorded_transcripts_still_pairs_caller_and_reply(tmp_path):
    # A voice agent with allow_pii=False records no lk.pii attributes at all.
    spans = [
        trace_span("agent_session", "01", 0, 20),
        step("user_turn", "02", 1, 3),
        step("agent_turn", "03", 4, 6, attrs=[("lk.e2e_latency", "double_value", 1.0)]),
        step("agent_speaking", "04", 4, 6, parent="03"),
        step("user_turn", "05", 8, 9),
        step("agent_turn", "06", 10, 12),
        step("agent_speaking", "07", 10, 12, parent="06"),
    ]
    with client_for(UnifiedServer(data_dir=tmp_path)) as client:
        upload_call(client, spans)
        first, second = get_exchanges(client)
    assert [turn["span_id"] for turn in first["agent_turns"]] == ["03"]
    assert [turn["span_id"] for turn in second["agent_turns"]] == ["06"]
    assert first["caller"]["missing"]["final_transcripts"] == "not recorded"
    assert "no caller transcript" not in first["flags"] + second["flags"]


def test_the_timed_reply_is_the_one_metrics_reports(tmp_path):
    # A short filler plays first and carries LiveKit's timing; the answer follows.
    spans = [
        trace_span("agent_session", "01", 0, 20),
        step("user_turn", "02", 1, 3, text="Is it open?"),
        step("agent_turn", "03", 3, 4, text="Let me check", attrs=[("lk.e2e_latency", "double_value", 1.0)]),
        step("agent_speaking", "04", 3, 4, parent="03"),
        step("agent_turn", "05", 5, 8, text="Yes, until ten"),
        step("agent_speaking", "06", 5, 8, parent="05"),
    ]
    with client_for(UnifiedServer(data_dir=tmp_path)) as client:
        upload_call(client, spans)
        [exchange] = get_exchanges(client)
        [point] = client.get("/api/sessions/demo/metrics").json()["user_bot_latency"]["data_points"]
    assert [turn["status"] for turn in exchange["agent_turns"]] == ["spoken", "spoken"]
    assert exchange["timing"]["total_ms"] == point["latency_ms"] == 1000
    assert exchange["timing"]["total_source"] == "measured"
    assert "reply not timed by LiveKit" not in exchange["flags"]


def test_a_reply_that_ends_the_call_is_not_called_played_without_speech(tmp_path):
    # LiveKit nests the end-call tool under the agent turn that wrote the goodbye.
    spans = [
        trace_span("agent_session", "01", 0, 20),
        step("user_turn", "02", 1, 3, text="That's all"),
        step("agent_turn", "03", 3, 6),
        step("llm_node", "04", 3, 4, parent="03"),
        step("llm_request", "05", 3, 4, parent="04", text="Goodbye then"),
        step("function_tool", "06", 4, 5, parent="03", attrs=[("gen_ai.tool.name", "string_value", "end_call")]),
    ]
    with client_for(UnifiedServer(data_dir=tmp_path)) as client:
        upload_call(client, spans)
        [exchange] = get_exchanges(client)
    [turn] = exchange["agent_turns"]
    assert turn["status"] is None
    assert turn["missing"]["status"] == "no speech evidence"
    assert exchange["tools"][0]["name"] == "end_call"
    assert exchange["tools"][0]["link"] == "saved parent"
    assert "no reply recorded as played" in exchange["flags"]


def test_stage_delays_from_the_report_agree_with_metrics(tmp_path):
    # Without span attributes, LiveKit's report keeps the delays on the caller's entry.
    spans = [
        trace_span("agent_session", "01", 0, 20),
        step("user_turn", "02", 1, 3, text="Hello"),
        step("agent_turn", "03", 4, 6, text="Hi", attrs=[("lk.e2e_latency", "double_value", 1.5)]),
        step("agent_speaking", "04", 4, 6, parent="03"),
    ]
    report = [
        message("user", "Hello", 1, 3, transcription_delay=0.2, end_of_turn_delay=0.6),
        message("assistant", "Hi", 4, 6),
    ]
    with client_for(UnifiedServer(data_dir=tmp_path)) as client:
        upload_call(client, spans, report=report)
        [exchange] = get_exchanges(client)
        breakdown = client.get("/api/sessions/demo/metrics").json()["turn_breakdown"]
    assert exchange["timing"]["transcription_delay_ms"] == pytest.approx(200)
    assert exchange["timing"]["extra_end_of_turn_wait_ms"] == pytest.approx(400)
    assert breakdown["transcription"]["data_points"][0]["latency_ms"] == pytest.approx(200)
    assert breakdown["endpointing"]["data_points"][0]["latency_ms"] == pytest.approx(600)


def test_an_empty_recording_is_reported_as_empty(tmp_path):
    with client_for(UnifiedServer(data_dir=tmp_path)) as client:
        upload_call(client, [
            trace_span("agent_session", "01", 0, 5),
            step("user_turn", "02", 1, 2, text="Hello"),
        ], audio=b"")
        [line] = client.get("/api/sessions/demo/conversation").json()["messages"]
    assert line["missing"]["audio_start_seconds"] == "the recording is empty"


def test_overlapping_tool_keeps_its_parent_and_does_not_claim_a_reply(tmp_path):
    spans = [
        trace_span("agent_session", "01", 0, 20),
        step("user_turn", "02", 1, 3, text="Cancel the order"),
        step("agent_turn", "03", 3, 8),
        step("llm_request", "04", 3, 4, parent="03"),
        step("function_tool", "05", 4, 8, parent="03", attrs=[
            ("gen_ai.tool.name", "string_value", "cancel_order"),
        ]),
        step("user_turn", "06", 6, 9, text="Is it canceled?"),
        step("agent_turn", "07", 9, 12, text="It is"),
        step("agent_speaking", "08", 10, 11, parent="07"),
    ]
    with client_for(UnifiedServer(data_dir=tmp_path)) as client:
        upload_call(client, spans, report=[
            message("user", "Cancel my order", 1, 2),
            message("user", "Is it canceled?", 6, 8),
        ])
        first, second = get_exchanges(client)
    assert first["caller"]["final_transcripts"] == ["Cancel the order"]
    [history] = first["caller"]["history"]
    assert history["content"] == "Cancel my order"
    assert history["link"] == "guessed from time"
    assert first["agent_turns"][0]["status"] is None
    assert first["drafts"][0]["status"] != "spoken"
    assert first["tools"][0]["link"] == "saved parent"
    assert second["tools"][0]["link"] == "overlaps in time"
    assert first["tools"][0]["span_id"] == second["tools"][0]["span_id"] == "05"


def test_tool_in_the_winning_generation_does_not_hide_an_earlier_discard(tmp_path):
    spans = [
        trace_span("agent_session", "01", 0, 20),
        step("user_turn", "02", 1, 5, text="Check the order"),
        step("agent_turn", "03", 3, 11, text="It's ready", events=[
            {"name": "preemptive_generation_discarded", "time_unix_nano": (RECORDING_START + 5) * 10**9},
        ]),
        step("llm_request", "04", 3, 6, parent="03", attrs=[
            ("lk.pii.chat_ctx", "string_value", '[{"text":"This is input, not a draft"}]'),
        ]),
        step("llm_request", "05", 5, 6, parent="03"),
        step("function_tool", "06", 6, 7, parent="03"),
        step("llm_request", "07", 7, 8, parent="03", text="It's ready", attrs=[
            ("lk.input.delta", "bool_value", True),
            ("lk.input.base_span_id", "string_value", "05"),
            ("lk.input.dropped_from_base", "int_value", "0"),
            ("gen_ai.input.messages", "string_value", '[{"role":"tool"}]'),
        ]),
        step("agent_speaking", "08", 9, 10, parent="03"),
    ]
    with client_for(UnifiedServer(data_dir=tmp_path)) as client:
        upload_call(client, spans)
        [exchange] = get_exchanges(client)
    discarded, tool_request, spoken = exchange["drafts"]
    assert (discarded["status"], discarded["dropped"], discarded["text"]) == ("abandoned", True, None)
    assert tool_request["dropped"] is False
    assert spoken["status"] == "spoken"
    assert spoken["request"]["base_span_id"] == "05"
    assert spoken["request"]["messages"] == [{"role": "tool"}]
    assert spoken["request"]["complete"] is False
