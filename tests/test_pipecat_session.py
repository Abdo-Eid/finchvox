"""A stored Pipecat session, read through the same HTTP API the UI uses.

Finchvox's focus is LiveKit; Pipecat support is kept working but not extended
(see AGENTS.md). This synthetic session protects the Pipecat side of the shared
server and UI code on every test run, without installing Pipecat. The span and
attribute names follow Pipecat 1.14's own tracing code
(pipecat/utils/tracing/turn_trace_observer.py, service_decorators.py and
service_attributes.py): a "conversation" span, "turn" spans, and "stt", "llm"
and "tts" spans from the "pipecat" tracer. No real call data is used.
"""

import asyncio
import json
import logging
import socket
import threading
import time
import wave

import pytest
import uvicorn
from fastapi import FastAPI
from fastapi.testclient import TestClient
from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor

from finchvox.client import Connection
from finchvox.server import UnifiedServer
from tests.auth_helpers import http_client, upload_token
from tests.file_session_fixtures import register_file_fixture_routes

SESSION_ID = "0123456789abcdef0123456789abcdef"
T0 = 1_800_000_000_000_000_000  # nanoseconds
SECOND = 1_000_000_000


def attribute(key, value):
    if isinstance(value, bool):
        encoded = {"bool_value": value}
    elif isinstance(value, int):
        encoded = {"int_value": str(value)}
    elif isinstance(value, float):
        encoded = {"double_value": value}
    else:
        encoded = {"string_value": value}
    return {"key": key, "value": encoded}


def pipecat_span(name, span_id, parent_id, start_s, end_s, attributes=(), status=None):
    span = {
        "name": name,
        "trace_id_hex": SESSION_ID,
        "span_id_hex": span_id,
        "parent_span_id_hex": parent_id,
        "start_time_unix_nano": str(T0 + int(start_s * SECOND)),
        "end_time_unix_nano": str(T0 + int(end_s * SECOND)),
        "attributes": [attribute(key, value) for key, value in attributes],
        "instrumentation_scope": {"name": "pipecat"},
        "resource": {"attributes": [attribute("service.name", "barista-bot")]},
    }
    if status:
        span["status"] = status
    return span


SPANS = [
    pipecat_span("conversation", "c0", None, 0, 20,
                 [("conversation.id", "conv-1"), ("conversation.type", "voice")]),
    # Turn 1: the user orders, the agent answers in two spoken sentences.
    pipecat_span("turn", "t1", "c0", 0, 8, [
        ("turn.number", 1), ("turn.type", "conversation"),
        ("turn.user_bot_latency_seconds", 1.2), ("turn.was_interrupted", False),
    ]),
    pipecat_span("stt", "s1", "t1", 1, 2, [
        ("transcript", "I'd like an oat latte."), ("is_final", True), ("metrics.ttfb", 0.25),
    ]),
    pipecat_span("llm", "l1", "t1", 2, 3, [
        ("output", "Sure. One oat latte coming up."), ("metrics.ttfb", 0.6),
    ]),
    pipecat_span("tts", "v1", "t1", 3, 4, [("text", "Sure."), ("metrics.ttfb", 0.3)]),
    pipecat_span("tts", "v2", "t1", 4, 6, [("text", "One oat latte coming up."), ("metrics.ttfb", 0.32)]),
    # Turn 2: the user cuts the agent off, and one TTS request fails.
    pipecat_span("turn", "t2", "c0", 8, 20, [
        ("turn.number", 2), ("turn.type", "conversation"),
        ("turn.user_bot_latency_seconds", 2.4), ("turn.was_interrupted", True),
    ]),
    pipecat_span("stt", "s2", "t2", 9, 10, [
        ("transcript", "Make it large."), ("is_final", True), ("metrics.ttfb", 0.27),
    ]),
    pipecat_span("llm", "l2", "t2", 10, 11, [("output", "A large one."), ("metrics.ttfb", 0.5)]),
    pipecat_span("tts", "v3", "t2", 11, 12, [("text", "A large one."), ("metrics.ttfb", 0.34)],
                 status={"code": "STATUS_CODE_ERROR", "message": "TTS connection reset"}),
]

LOGS = [
    {"time_unix_nano": str(T0 + 1 * SECOND), "severity_text": "INFO",
     "body": {"string_value": "User started speaking"}, "trace_id_hex": SESSION_ID, "span_id_hex": "s1"},
    {"time_unix_nano": str(T0 + 11 * SECOND), "severity_text": "ERROR",
     "body": {"string_value": "TTS connection reset"}, "trace_id_hex": SESSION_ID, "span_id_hex": "v3"},
]


def write_wav_chunk(path, seconds=0.1, rate=16000):
    with wave.open(str(path), "wb") as chunk:
        chunk.setnchannels(1)
        chunk.setsampwidth(2)
        chunk.setframerate(rate)
        chunk.writeframes(b"\x00\x00" * int(rate * seconds))


@pytest.fixture
def client(tmp_path):
    session_dir = tmp_path / "sessions" / SESSION_ID
    (session_dir / "audio").mkdir(parents=True)
    (session_dir / f"trace_{SESSION_ID}.jsonl").write_text(
        "".join(json.dumps(span) + "\n" for span in SPANS)
    )
    (session_dir / f"logs_{SESSION_ID}.jsonl").write_text(
        "".join(json.dumps(log) + "\n" for log in LOGS)
    )
    # Pipecat uploads audio as numbered WAV chunks, not one finished recording.
    write_wav_chunk(session_dir / "audio" / "chunk_0000.wav")
    write_wav_chunk(session_dir / "audio" / "chunk_0001.wav")

    app = FastAPI()
    register_file_fixture_routes(app, tmp_path)
    return TestClient(app)


def test_listed_as_a_pipecat_session(client):
    [session] = client.get("/api/sessions").json()["sessions"]

    assert session["session_id"] == SESSION_ID
    assert session["platform"] == "pipecat"
    assert session["service_name"] == "barista-bot"
    assert session["trace"]["turn_count"] == 2
    assert session["error_count"] == 1
    assert session["log_count"] == 2


def test_trace_is_normalized_by_the_pipecat_adapter(client):
    trace = client.get(f"/api/sessions/{SESSION_ID}/trace").json()
    by_id = {span["span_id_hex"]: span["_normalized"] for span in trace["spans"]}

    assert trace["platform"] == "pipecat"
    assert by_id["c0"]["category"] == "root"
    assert by_id["t1"]["category"] == "turn"
    assert [by_id[s]["category"] for s in ("s1", "l1", "v1")] == ["stt", "llm", "tts"]
    assert by_id["s1"]["transcript"] == "I'd like an oat latte."
    assert by_id["l1"]["ttfb_seconds"] == pytest.approx(0.6)
    assert by_id["v3"]["is_error"] is True
    assert by_id["v3"]["error_message"] == "TTS connection reset"


def test_conversation_shows_each_reply_once(client):
    # Pipecat records a reply twice: the whole text on the "llm" span ("output")
    # and the spoken sentences on the "tts" spans ("text"). The transcript must
    # show what was spoken, once.
    messages = client.get(f"/api/sessions/{SESSION_ID}/conversation").json()["messages"]

    assert [(m["role"], m["content"], m["was_interrupted"]) for m in messages] == [
        ("user", "I'd like an oat latte.", False),
        ("assistant", "Sure. One oat latte coming up.", False),
        ("user", "Make it large.", False),
        ("assistant", "A large one.", True),
    ]


def test_a_text_only_bot_shows_the_llm_reply():
    from finchvox.adapters import PipecatAdapter
    from finchvox.conversation import Conversation

    spans = [span for span in SPANS if span["name"] != "tts"]
    messages = Conversation(PipecatAdapter().normalize_spans(spans)).to_dict_list()

    assert [m["content"] for m in messages if m["role"] == "assistant"] == [
        "Sure. One oat latte coming up.", "A large one.",
    ]


def test_metrics_cover_every_service_and_the_turn_latency(client):
    metrics = client.get(f"/api/sessions/{SESSION_ID}/metrics").json()

    assert sorted(metrics["services"]) == ["llm", "stt", "tts"]
    assert metrics["series"]["tts"]["stats"]["count"] == 3
    assert metrics["series"]["llm"]["stats"]["max_ms"] == pytest.approx(600)
    latencies = [p["latency_ms"] for p in metrics["user_bot_latency"]["data_points"]]
    assert latencies == pytest.approx([1200, 2400])


def test_logs_are_served_in_time_order(client):
    logs = client.get(f"/api/sessions/{SESSION_ID}/logs").json()

    assert logs["total_count"] == 2
    assert [log["severity_text"] for log in logs["logs"]] == ["INFO", "ERROR"]


def test_chunked_audio_is_reported_and_merged_for_playback(client):
    status = client.get(f"/api/sessions/{SESSION_ID}/audio/status").json()
    assert status["finalized"] is False
    assert status["chunk_count"] == 2

    audio = client.get(f"/api/sessions/{SESSION_ID}/audio")
    assert audio.status_code == 200
    assert audio.content[:4] == b"RIFF"


@pytest.fixture
def listening_server(tmp_path):
    """A real Finchvox listener, so the client code talks to it over HTTP."""
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    server = UnifiedServer(data_dir=tmp_path / "data", port=port)
    listener = uvicorn.Server(
        uvicorn.Config(server.app, host="127.0.0.1", port=port, log_level="warning")
    )
    thread = threading.Thread(target=listener.run, daemon=True)
    thread.start()
    deadline = time.monotonic() + 10
    while not listener.started and time.monotonic() < deadline:
        time.sleep(0.05)
    assert listener.started
    yield server, f"http://127.0.0.1:{port}"
    listener.should_exit = True
    thread.join(timeout=10)


def eventually(read, done, seconds=10):
    deadline = time.monotonic() + seconds
    while True:
        value = read()
        if done(value) or time.monotonic() >= deadline:
            return value
        time.sleep(0.05)


def test_a_pipecat_session_sent_by_the_client_replays_end_to_end(listening_server):
    """Traces, logs, audio parts and environment, sent by finchvox.pipecat's own
    client code with an upload credential, then read back through the UI API.

    Needs the real Pipecat SDK, so it runs with the release-time Pipecat checks
    in docs/DEVELOPMENT.md; the rest of this file needs no Pipecat install."""
    pytest.importorskip("pipecat")
    from finchvox.environment import EnvironmentSpanProcessor, capture_environment
    from finchvox.pipecat import FinchvoxProcessor

    server, url = listening_server
    connection = Connection(url, upload_token(server))

    # Traces and logs: the OTLP/HTTP exporters init() would configure.
    provider = TracerProvider(resource=Resource.create({"service.name": "barista-bot"}))
    provider.add_span_processor(SimpleSpanProcessor(connection.span_exporter()))
    capture_environment()
    provider.add_span_processor(EnvironmentSpanProcessor(connection))
    log_handler, log_provider = connection.log_handler("barista-bot")
    app_logger = logging.getLogger("finchvox.tests.barista")
    app_logger.propagate = False
    app_logger.setLevel(logging.INFO)
    app_logger.addHandler(log_handler)
    tracer = provider.get_tracer("pipecat")
    try:
        with tracer.start_as_current_span("conversation") as conversation:
            trace_id = format(conversation.get_span_context().trace_id, "032x")
            with tracer.start_as_current_span("turn", attributes={"turn.number": 1}):
                with tracer.start_as_current_span(
                    "stt", attributes={"transcript": "I'd like an oat latte.", "is_final": True}
                ):
                    app_logger.info("User started speaking")
                with tracer.start_as_current_span(
                    "llm", attributes={"output": "Sure. One oat latte coming up."}
                ):
                    pass
                with tracer.start_as_current_span(
                    "tts", attributes={"text": "Sure. One oat latte coming up."}
                ):
                    pass
        assert log_provider.force_flush()
    finally:
        app_logger.removeHandler(log_handler)
        log_provider.shutdown()

    # Audio: numbered parts during the call, then the completion request.
    pcm = b"\x00\x00" * 3200
    metadata = {"timestamp": "20270101_000000", "sample_rate": 16000, "num_channels": 2}
    processor = FinchvoxProcessor()
    processor._connection = connection

    async def send_audio():
        for number in range(2):
            assert await processor._upload_chunk(trace_id, number, pcm, metadata)
        await processor._complete_recording(trace_id)

    asyncio.run(send_audio())

    with http_client(server, base_url=url) as client:
        [session] = eventually(
            lambda: client.get("/api/sessions").json()["sessions"], lambda found: len(found) == 1
        )
        call = f"/api/sessions/{session['session_id']}"
        assert session["platform"] == "pipecat"
        assert session["service_name"] == "barista-bot"

        trace = client.get(f"{call}/trace").json()
        assert trace["platform"] == "pipecat"
        assert sorted(span["name"] for span in trace["spans"]) == ["conversation", "llm", "stt", "tts", "turn"]

        logs = eventually(lambda: client.get(f"{call}/logs").json(), lambda found: found["total_count"] == 1)
        assert [log["body"]["string_value"] for log in logs["logs"]] == ["User started speaking"]

        environment = eventually(
            lambda: client.get(f"{call}/environment"), lambda response: response.status_code == 200
        ).json()
        assert environment["python"]["version"]

        # "recording/complete" finished the two parts into one recording at once.
        status = eventually(
            lambda: client.get(f"{call}/audio/status").json(), lambda found: found.get("finalized") is True
        )
        assert status["finalized"] is True
        audio = client.get(f"{call}/audio")
        assert audio.status_code == 200
        assert audio.content[:4] == b"OggS"

        assert client.delete(call).status_code == 204
        assert client.get(f"{call}/audio").status_code == 404
        # A late part for a deleted call is refused, not stored again.
        assert asyncio.run(processor._upload_chunk(trace_id, 2, pcm, metadata)) is False
        assert client.get(f"{call}/audio").status_code == 404
