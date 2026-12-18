import json
from contextlib import closing

from fastapi.testclient import TestClient

from finchvox.server import UnifiedServer
from tests.auth_helpers import OPERATOR, client_for
from tests.test_conversation_audio import RECORDING_START, opus_header, upload_call
from tests.test_exchanges import message, step

SUMMARY = "/api/v1/sessions/demo/summary"


def test_call_summary_only_shares_instructions_with_a_content_key(tmp_path):
    server = UnifiedServer(data_dir=tmp_path)
    spans = [
        step("agent_session", "01", 0, 8, parent="", attrs=[
            ("finchvox.label.variant", "string_value", "demo"),
        ]),
        step("user_turn", "02", 1, 3, text="private caller words", attrs=[
            ("gen_ai.provider.name", "string_value", "stt-provider"),
            ("gen_ai.request.model", "string_value", "stt-model"),
        ]),
        step("agent_turn", "03", 3, 6, text="private agent words", attrs=[
            ("lk.e2e_latency", "double_value", 2),
        ]),
        step("llm_request", "04", 3, 4, parent="03", text="private draft"),
        step("tts_request", "05", 4, 5, parent="03", attrs=[
            ("gen_ai.request.model", "string_value", "tts-model"),
        ]),
    ]
    updates = [
        {"type": "agent_config_update", "created_at": RECORDING_START, "instructions": "private instructions"},
        {"type": "agent_config_update", "created_at": RECORDING_START + 4, "instructions": "x" * 20_000},
    ]
    with client_for(server) as browser:
        upload_call(browser, spans, audio=opus_header(2), report={
            "chat_history": {"items": [
                *updates, message("user", "private caller words", 1, 3),
                message("assistant", "private agent words", 5, 6),
            ]},
            "options": {"min_endpointing_delay": 0.5, "allow_interruptions": True,
                        "min_interruption_words": "private report value", "turn_detector": "private detector name"},
        })
        key_id, key = server.accounts.issue_assistant_key(OPERATOR, "Test content client", "content_key")
        with closing(TestClient(server.app, base_url=server.origin)) as client:
            response = client.get(SUMMARY, headers=browser.timing)
            assert response.status_code == 200, response.text
            summary = response.json()
            assert "private" not in response.text
            assert "instructions" not in summary
            assert summary["duration_ms"] == 8000
            assert summary["labels"] == {"variant": "demo"}
            assert summary["models"]["stt"] == [{"provider": "stt-provider", "request_model": "stt-model"}]
            assert summary["turn_settings"]["min_endpointing_delay"] == 0.5
            assert summary["turn_settings"]["allow_interruptions"] is True
            assert summary["turn_settings"]["min_interruption_words"] is None
            assert summary["reply_count"] == summary["timed_reply_count"] == 1
            assert summary["has_recording"] is True
            assert summary["slowest_reply"]["source"] == "measured"
            assert summary["slowest_reply"]["latency_ms"] == 2000
            response = client.get(SUMMARY, headers={"Authorization": f"Bearer {key}"})
            assert response.status_code == 200, response.text
            first, second = response.json()["instructions"]
            assert first["text"] == "private instructions"
            assert second["truncated"] and len(second["text"]) < 20_000
            assert "private caller words" not in response.text
            assert client.get(SUMMARY, headers=browser.upload).status_code == 401
    events = [json.loads(line) for path in server.audit.directory.glob("*.jsonl")
              for line in path.read_text().splitlines()]
    assert [(event["identity"], event["key_id"], event["key_name"])
            for event in events if event["action"] == "content_read"] == [
        ("operator (content key)", key_id, "Test content client"),
    ]


def test_a_browser_sign_in_asks_analysis_questions_but_not_mcp(tmp_path):
    server = UnifiedServer(data_dir=tmp_path)
    question = {"dataset": "calls", "from": "2027-01-15T00:00:00Z", "to": "2027-01-16T00:00:00Z", "limit": 1}
    with client_for(server, credential=None) as browser:
        upload_call(browser, [step("agent_session", "01", 0, 8, parent="")], report={"chat_history": {"items": [
            {"type": "agent_config_update", "created_at": RECORDING_START, "instructions": "Synthetic instructions"},
        ]}})
        assert browser.get("/api/v1/catalog").status_code == 200
        response = browser.post("/api/v1/query", json=question)
        assert response.status_code == 200, response.text
        # The cookie works only from the same origin, as for any browser write.
        assert browser.post("/api/v1/query", json=question, headers={"Origin": "https://another.example"}).status_code == 403
        # The person can read the call's content in replay, so the summary includes it.
        summary = browser.get(SUMMARY).json()
        assert summary["instructions"][0]["text"] == "Synthetic instructions"
        # MCP stays for assistants with their own keys.
        assert browser.post("/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"}).status_code == 401
        # A wrong key is not rescued by the cookie.
        assert browser.get("/api/v1/catalog", headers={"Authorization": "Bearer wrong"}).status_code == 401
        with closing(TestClient(server.app, base_url=server.origin)) as stranger:
            assert stranger.get("/api/v1/catalog").status_code == 401


def test_summary_explains_missing_report_and_recording(tmp_path):
    server = UnifiedServer(data_dir=tmp_path)
    with client_for(server) as browser:
        upload_call(browser, [step("agent_session", "01", 0, 8, parent="")])
        _, key = server.accounts.issue_assistant_key(OPERATOR, "Test content client", "content_key")
        response = browser.get(SUMMARY, headers={"Authorization": f"Bearer {key}"})
        assert response.status_code == 200, response.text
        summary = response.json()
    assert summary["has_recording"] is False
    assert not summary["instructions"]
    assert summary["missing"]["instructions"]
    assert summary["missing"]["turn_settings"]
