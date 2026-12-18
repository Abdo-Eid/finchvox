"""The two-line LiveKit hookup: finchvox.livekit.init() plus on_session_end."""

import asyncio
import json
import sys
from types import ModuleType
from unittest.mock import Mock

import pytest
from aiohttp import web

import finchvox.livekit as livekit_helpers
from finchvox.client import Connection

TOKEN = "fvox_upload_test_token"


class FakeJobContext:
    """The parts of livekit.agents.JobContext that on_session_end uses."""

    def __init__(self, report=None, report_error=None):
        self._report = report if report is not None else {"job_id": "AJ_1"}
        self._report_error = report_error
        self.shutdown_callbacks = []

    def make_session_report(self):
        if self._report_error:
            raise self._report_error
        return self._report

    def add_shutdown_callback(self, callback):
        self.shutdown_callbacks.append(callback)


@pytest.fixture(autouse=True)
def fresh_state(monkeypatch):
    monkeypatch.setattr(livekit_helpers, "_tracer_provider", None)
    monkeypatch.setattr(livekit_helpers, "_logger_provider", None)
    monkeypatch.setattr(livekit_helpers, "_connection", None)
    monkeypatch.delenv("FINCHVOX_URL", raising=False)
    monkeypatch.setenv("FINCHVOX_UPLOAD_TOKEN", TOKEN)


@pytest.fixture
def initialized(monkeypatch):
    """Runs init() with LiveKit and the exporters replaced by mocks."""
    from opentelemetry.exporter.otlp.proto.http import trace_exporter
    from opentelemetry.sdk import trace as sdk_trace
    from opentelemetry.sdk.trace import export

    telemetry = ModuleType("livekit.agents.telemetry")
    telemetry.set_tracer_provider = Mock()
    monkeypatch.setitem(sys.modules, "livekit.agents.telemetry", telemetry)
    provider = Mock()
    provider.force_flush.return_value = True
    monkeypatch.setattr(sdk_trace, "TracerProvider", Mock(return_value=provider))
    monkeypatch.setattr(trace_exporter, "OTLPSpanExporter", Mock())
    monkeypatch.setattr(export, "BatchSpanProcessor", Mock())
    monkeypatch.setattr(livekit_helpers, "capture_environment", Mock())
    monkeypatch.setattr(Connection, "check_in_background", Mock())

    def init(**kwargs):
        livekit_helpers.init(capture_logs=False, **kwargs)
        return provider

    return init


@pytest.fixture
def uploads(monkeypatch):
    """Records upload_session_artifacts calls and the order of flushes and uploads."""
    calls = []

    async def fake_upload(report, *, audio_path=None, url=None, token=None):
        calls.append(("upload", {"report": report, "audio_path": audio_path, "url": url, "token": token}))

    real_flush = livekit_helpers.flush

    def recording_flush(*args, **kwargs):
        calls.append(("flush", None))
        return real_flush(*args, **kwargs)

    monkeypatch.setattr(livekit_helpers, "upload_session_artifacts", fake_upload)
    monkeypatch.setattr(livekit_helpers, "flush", recording_flush)
    return calls


class TestProviderMemory:
    def test_flush_without_arguments_flushes_the_initialized_provider(self, initialized):
        provider = initialized()

        assert livekit_helpers.flush() is True
        provider.force_flush.assert_called_once()

    def test_flush_with_an_explicit_provider_still_works(self, initialized):
        initialized()
        other = Mock()
        other.force_flush.return_value = True

        assert livekit_helpers.flush(other) is True
        other.force_flush.assert_called_once()

    def test_flush_before_init_has_nothing_to_do(self):
        assert livekit_helpers.flush() is True


class TestOnSessionEnd:
    def test_reports_flushes_then_uploads(self, initialized, uploads):
        initialized()
        ctx = FakeJobContext(report={"job_id": "AJ_7"})

        asyncio.run(livekit_helpers.on_session_end(ctx))

        assert [step for step, _ in uploads] == ["flush", "upload"]
        assert uploads[1][1]["report"] == {"job_id": "AJ_7"}

    def test_uploads_with_the_url_and_credential_init_was_given(self, initialized):
        received = []

        async def session_report(request):
            form = await request.post()
            received.append(
                (
                    request.headers.get("Authorization"),
                    json.loads(form["report"].file.read()),
                )
            )
            return web.json_response({"status": "accepted"}, status=202)

        async def run():
            app = web.Application()
            app.router.add_post("/ingest/v1/livekit/session-report", session_report)
            runner = web.AppRunner(app)
            await runner.setup()
            site = web.TCPSite(runner, "127.0.0.1", 0)
            await site.start()
            port = site._server.sockets[0].getsockname()[1]
            try:
                initialized(url=f"http://127.0.0.1:{port}", token="fvox_explicit")
                return await livekit_helpers.finalize_session(FakeJobContext(report={"job_id": "AJ_9"}))
            finally:
                await runner.cleanup()

        assert asyncio.run(run()) is True
        assert received == [("Bearer fvox_explicit", {"job_id": "AJ_9"})]

    def test_registers_a_flush_for_spans_that_end_after_it(self, initialized, uploads):
        provider = initialized()
        ctx = FakeJobContext()

        asyncio.run(livekit_helpers.on_session_end(ctx))
        provider.force_flush.reset_mock()
        assert len(ctx.shutdown_callbacks) == 1
        asyncio.run(ctx.shutdown_callbacks[0]())

        provider.force_flush.assert_called_once()

    @pytest.mark.parametrize(
        "error",
        [
            RuntimeError("Cannot prepare report, no AgentSession was found"),
            RuntimeError("the RecorderIO is still recording"),
        ],
    )
    def test_report_errors_never_reach_the_agent(self, initialized, uploads, error, caplog):
        initialized()

        asyncio.run(livekit_helpers.on_session_end(FakeJobContext(report_error=error)))

        assert [step for step, _ in uploads if step == "upload"] == []
        assert "Finchvox" in caplog.text

    def test_upload_errors_never_reach_the_agent(self, initialized, monkeypatch, caplog):
        initialized()

        async def failing_upload(*args, **kwargs):
            raise OSError("Finchvox is not running")

        monkeypatch.setattr(livekit_helpers, "upload_session_artifacts", failing_upload)

        asyncio.run(livekit_helpers.on_session_end(FakeJobContext()))

        assert "Finchvox is not running" in caplog.text

    def test_works_even_without_init(self, uploads):
        asyncio.run(livekit_helpers.on_session_end(FakeJobContext()))

        # No init(): the upload resolves FINCHVOX_URL and FINCHVOX_UPLOAD_TOKEN itself.
        assert uploads[-1][1]["url"] is None
        assert uploads[-1][1]["token"] is None


class TestFinalizeSession:
    """For agents that already have their own on_session_end."""

    def test_returns_true_when_finchvox_accepted_the_upload(self, initialized, uploads):
        initialized()

        assert asyncio.run(livekit_helpers.finalize_session(FakeJobContext())) is True

    def test_returns_false_instead_of_raising(self, initialized, uploads):
        initialized()
        ctx = FakeJobContext(report_error=RuntimeError("no AgentSession"))

        assert asyncio.run(livekit_helpers.finalize_session(ctx)) is False

    def test_accepts_its_own_recording(self, initialized, uploads):
        initialized()

        asyncio.run(livekit_helpers.finalize_session(FakeJobContext(), audio_path="call.ogg"))

        assert uploads[-1][1]["audio_path"] == "call.ogg"


def test_livekit_accepts_on_session_end_as_its_callback():
    """The real AgentServer takes the helper exactly as the docs show."""
    agents = pytest.importorskip("livekit.agents")
    server = agents.AgentServer()

    @server.rtc_session(on_session_end=livekit_helpers.on_session_end)
    async def entrypoint(ctx):
        pass

    assert server._session_end_fnc is livekit_helpers.on_session_end
