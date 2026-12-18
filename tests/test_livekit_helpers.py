import asyncio
import json

import aiohttp
import pytest
from aiohttp import web

from finchvox.livekit import session_report_json, upload_session_artifacts

TOKEN = "fvox_upload_test_token"
REPORT = {"job_id": "AJ_synthetic", "room_name": "local-room"}
RECORDING = b"recording bytes " * 1000


def test_session_report_json_accepts_dict():
    rendered = session_report_json({"room_name": "local-room", "events": []})

    assert '"room_name": "local-room"' in rendered


def test_session_report_serializer_uses_current_sdk_to_dict_defaults():
    class Report:
        # SessionReport.to_dict in LiveKit 1.8.9 still includes history/events
        # by default, and converts its Path to a JSON-safe string itself.
        def to_dict(self, *, include_chat_history=True, include_events=True):
            assert include_chat_history is True
            assert include_events is True
            return {
                "sdk_version": "1.8.9",
                "audio_recording_path": "session.ogg",
                "audio_recording_started_at": 1_700_000_000.5,
                "chat_history": {"items": []},
                "events": [],
            }

    report = json.loads(session_report_json(Report()))
    assert report["sdk_version"] == "1.8.9"
    assert report["audio_recording_started_at"] == 1_700_000_000.5
    assert report["chat_history"] == {"items": []}


def _run_upload_against(status, **upload_kwargs):
    """Serve one response status and record what the upload sent."""
    received = []

    async def session_report(request):
        form = await request.post()
        received.append(
            {
                "authorization": request.headers.get("Authorization"),
                "path": request.path,
                "report": json.loads(form["report"].file.read()),
                "audio": form["audio"].file.read() if "audio" in form else None,
            }
        )
        return web.json_response({"status": status}, status=status)

    async def run():
        app = web.Application(client_max_size=10 * 1024 * 1024)
        app.router.add_post("/ingest/v1/livekit/session-report", session_report)
        runner = web.AppRunner(app)
        await runner.setup()
        site = web.TCPSite(runner, "127.0.0.1", 0)
        await site.start()
        port = site._server.sockets[0].getsockname()[1]
        try:
            await upload_session_artifacts(
                upload_kwargs.pop("report", REPORT),
                url=f"http://127.0.0.1:{port}",
                token=TOKEN,
                **upload_kwargs,
            )
            return None
        except Exception as error:  # noqa: BLE001 - the test inspects whatever was raised
            return error
        finally:
            await runner.cleanup()

    return asyncio.run(run()), received


def test_report_and_recording_are_posted_with_the_bearer_credential(tmp_path):
    recording = tmp_path / "session.ogg"
    recording.write_bytes(RECORDING)

    error, received = _run_upload_against(202, audio_path=recording)

    assert error is None
    assert received == [
        {
            "authorization": f"Bearer {TOKEN}",
            "path": "/ingest/v1/livekit/session-report",
            "report": REPORT,
            "audio": RECORDING,
        }
    ]


def test_report_without_a_recording_is_still_posted_with_its_events():
    """The events keep the interim transcripts, which nothing else stores."""
    interim = {"type": "user_input_transcribed", "transcript": "zero one", "is_final": False}
    report = {**REPORT, "events": [interim]}
    error, received = _run_upload_against(202, report=report)

    assert error is None
    assert received[0]["report"] == report
    assert received[0]["audio"] is None
    assert received[0]["authorization"] == f"Bearer {TOKEN}"


def test_recording_defaults_to_the_reports_own_path(tmp_path):
    recording = tmp_path / "session.ogg"
    recording.write_bytes(RECORDING)

    error, received = _run_upload_against(
        202, report={**REPORT, "audio_recording_path": str(recording)}
    )

    assert error is None
    assert received[0]["audio"] == RECORDING


@pytest.mark.parametrize("status", [400, 401, 413, 415, 500])
def test_report_upload_reports_http_errors(tmp_path, status):
    recording = tmp_path / "session.ogg"
    recording.write_bytes(RECORDING)

    error, received = _run_upload_against(status, audio_path=recording)

    assert isinstance(error, aiohttp.ClientResponseError)
    assert error.status == status
    assert len(received) == 1


def test_report_upload_times_out_when_finchvox_never_replies(monkeypatch):
    from finchvox import livekit as livekit_module

    monkeypatch.setattr(
        livekit_module, "_UPLOAD_TIMEOUT", aiohttp.ClientTimeout(sock_read=0.05)
    )

    async def run():
        received = asyncio.Event()
        closed = asyncio.Event()

        async def accept_without_reply(reader, writer):
            try:
                await reader.readuntil(b"\r\n\r\n")
                received.set()
                await reader.read()
            finally:
                writer.close()
                closed.set()

        server = await asyncio.start_server(accept_without_reply, "127.0.0.1", 0)
        async with server:
            port = server.sockets[0].getsockname()[1]
            with pytest.raises(aiohttp.SocketTimeoutError):
                async with asyncio.timeout(3):
                    await livekit_module.upload_session_artifacts(
                        {"job_id": "AJ_synthetic"}, url=f"http://127.0.0.1:{port}", token=TOKEN
                    )
            assert received.is_set()
            await asyncio.wait_for(closed.wait(), timeout=3)

    asyncio.run(run())
