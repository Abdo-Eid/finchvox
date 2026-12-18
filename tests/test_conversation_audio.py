import io
import json
import shlex
import shutil
import subprocess
import wave
from zipfile import ZipFile

import pytest

from finchvox.server import UnifiedServer
from tests.auth_helpers import client_for

RECORDING_START = 1_800_000_000


def opus_header(channels, *, channel_mapping=b"\x00"):
    # The first Ogg page, containing only the Opus identification packet.
    packet = b"OpusHead\x01" + bytes([channels]) + bytes(8) + channel_mapping
    return b"OggS\x00\x02" + bytes(20) + bytes([1, len(packet)]) + packet


def trace_span(name, span_id, start, end, *, parent="", text=None):
    span = {
        "name": name,
        "span_id_hex": span_id,
        "parent_span_id_hex": parent,
        "start_time_unix_nano": (RECORDING_START + start) * 10**9,
        "end_time_unix_nano": (RECORDING_START + end) * 10**9,
    }
    if text is not None:
        key = "lk.pii.user_transcript" if name == "user_turn" else "lk.pii.response.text"
        span["attributes"] = [{"key": key, "value": {"string_value": text}}]
    return span


def upload_call(client, spans, *, report=None, start=RECORDING_START, audio=None, logs=()):
    archive = io.BytesIO()
    with ZipFile(archive, "w") as output:
        output.writestr("demo/trace_demo.jsonl", "\n".join(map(json.dumps, spans)))
        output.writestr("demo/recording_start.json", json.dumps(None if start is None else start * 10**9))
        if report is not None:
            if isinstance(report, list):
                report = {"chat_history": {"items": report}}
            output.writestr("demo/livekit_report.json", json.dumps(report))
        if audio is not None:
            output.writestr("demo/audio.ogg", audio)
        if logs:
            output.writestr("demo/logs_demo.jsonl", "\n".join(map(json.dumps, logs)))
    response = client.post("/api/sessions/upload", files={"file": ("demo.zip", archive.getvalue())})
    assert response.status_code == 200, response.text


def import_call(client, spans, **options):
    upload_call(client, spans, **options)
    response = client.get("/api/sessions/demo/conversation")
    assert response.status_code == 200, response.text
    return response.json()["messages"]


def report_message(role, content, start, end):
    return {
        "type": "message", "role": role, "content": [content],
        "created_at": RECORDING_START + 15,
        "metrics": {
            "started_speaking_at": RECORDING_START + start,
            "stopped_speaking_at": RECORDING_START + end if end is not None else None,
        },
    }


def test_conversation_uses_report_speech_times_and_clips_the_speaker(tmp_path, store_factory):
    with client_for(UnifiedServer(data_dir=tmp_path / "data", store=store_factory())) as client:
        caller, agent, untimed = import_call(
            client, [trace_span("agent_session", "01", -1, 20)],
            audio=opus_header(2),
            report=[
                report_message("user", 'Please check "$(example)"', 0.125, 1.5),
                report_message("assistant", "I'll check.", 2.5, 3),
                report_message("assistant", "One moment.", 4, None),
            ],
        )
    assert caller["audio_start_seconds"] == pytest.approx(0.125, abs=1e-6)
    assert (caller["audio_end_seconds"], caller["audio_channel"]) == (1.5, 0)
    assert (agent["audio_start_seconds"], agent["audio_end_seconds"], agent["audio_channel"]) == (2.5, 3, 1)
    assert caller["ffmpeg_command"] == 'ffmpeg -ss 0.000 -i "<recording>" -t 1.750 -af "pan=mono|c0=c0" turn.wav'
    assert agent["ffmpeg_command"] == 'ffmpeg -ss 2.250 -i "<recording>" -t 1.000 -af "pan=mono|c0=c1" turn.wav'
    assert caller["missing"] == agent["missing"] == {}
    assert untimed["audio_start_seconds"] == 4
    assert untimed["audio_end_seconds"] is untimed["ffmpeg_command"] is None
    assert untimed["missing"]["audio_end_seconds"] == "speech end was not recorded"


@pytest.mark.parametrize(("start", "audio", "field", "reason"), [
    (RECORDING_START, None, "audio_start_seconds", "no finalized recording is available"),
    (None, opus_header(2), "audio_start_seconds", "the recording's start time is unknown"),
    (RECORDING_START, opus_header(1), "audio_channel", "the recording has no standard stereo Ogg Opus channel layout"),
    (RECORDING_START, opus_header(2, channel_mapping=b"\xff\x01\x01\x01\x00"), "audio_channel",
     "the recording has no standard stereo Ogg Opus channel layout"),
    (RECORDING_START, b"OggS" + bytes(23) + b"OpusHead\x01\x02", "audio_channel",
     "the recording has no standard stereo Ogg Opus channel layout"),
])
def test_conversation_explains_missing_recording_details(tmp_path, start, audio, field, reason):
    with client_for(UnifiedServer(data_dir=tmp_path)) as client:
        [message] = import_call(
            client, [trace_span("agent_session", "01", -1, 20)],
            start=start, audio=audio, report=[report_message("user", "Hello", 1, 2)],
        )
    assert message[field] is None
    assert message["missing"][field] == reason
    if field == "audio_start_seconds":
        assert message["audio_end_seconds"] is message["ffmpeg_command"] is None
    else:
        assert (message["audio_start_seconds"], message["audio_end_seconds"]) == (1, 2)
        assert message["ffmpeg_command"] == 'ffmpeg -ss 0.750 -i "<recording>" -t 1.500 turn.wav'


def test_trace_only_conversation_uses_linked_speaking_spans(tmp_path):
    spans = [
        trace_span("agent_session", "01", -1, 20),
        trace_span("user_turn", "02", 1, 5, parent="01", text="My order"),
        trace_span("user_speaking", "03", 1, 2, parent="02"),
        trace_span("user_speaking", "04", 3, 4, parent="02"),
        trace_span("user_speaking", "05", 4, 5, parent="01"),
        trace_span("agent_turn", "06", 5, 10, parent="01", text="It's ready."),
        trace_span("agent_speaking", "07", 7, 9, parent="06"),
        trace_span("agent_turn", "08", 11, 13, parent="01", text="Anything else?"),
    ]
    with client_for(UnifiedServer(data_dir=tmp_path)) as client:
        caller, agent, no_speech = import_call(client, spans, audio=opus_header(2))
    assert (caller["audio_start_seconds"], caller["audio_end_seconds"]) == (1, 4)
    assert (agent["audio_start_seconds"], agent["audio_end_seconds"]) == (7, 9)
    assert no_speech["audio_start_seconds"] is no_speech["audio_end_seconds"] is no_speech["ffmpeg_command"] is None
    assert no_speech["missing"]["audio_start_seconds"] == "speech start was not recorded"


@pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="FFmpeg is not installed")
def test_returned_clip_command_extracts_the_agent_channel_at_the_right_time(tmp_path):
    recording = tmp_path / "synthetic stereo.ogg"
    # Caller channel is silent. Agent channel is silent for 2 seconds, then has a tone.
    subprocess.run([
        "ffmpeg", "-v", "error", "-f", "lavfi", "-i", "aevalsrc=0|sin(2*PI*440*t)*gte(t\\,2):d=5",
        "-c:a", "libopus", str(recording),
    ], check=True, timeout=15)
    with client_for(UnifiedServer(data_dir=tmp_path / "data")) as client:
        [agent] = import_call(
            client, [trace_span("agent_session", "01", -1, 5)],
            audio=recording.read_bytes(), report=[report_message("assistant", "Hi", 2.5, 3)],
        )
    command = [
        str(recording) if arg == "<recording>" else arg
        for arg in shlex.split(agent["ffmpeg_command"])
    ]
    subprocess.run(command, check=True, cwd=tmp_path, timeout=15, capture_output=True)
    with wave.open(str(tmp_path / "turn.wav"), "rb") as clip:
        assert clip.getnchannels() == 1
        assert clip.getnframes() / clip.getframerate() == pytest.approx(1, abs=0.002)
        samples = memoryview(clip.readframes(clip.getframerate() // 2)).cast("h")
        assert max(samples) > 10_000  # The tone survives the cut and channel filter.
