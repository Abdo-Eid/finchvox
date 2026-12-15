import pytest

# Pipecat is an optional Finchvox integration. Skip this module cleanly for
# LiveKit-only development installs instead of failing test collection.
pytest.importorskip("pipecat")

import asyncio
from io import StringIO
from unittest.mock import AsyncMock, Mock

from aiohttp import web
from loguru import logger
from opentelemetry import trace
from opentelemetry.trace import NonRecordingSpan, SpanContext, TraceFlags
from pipecat.frames.frames import EndFrame, StartFrame
from pipecat.processors.frame_processor import FrameDirection

import finchvox.pipecat
from finchvox.client import Connection
from finchvox.pipecat import FinchvoxProcessor

TOKEN = "fvox_upload_test_token"
TRACE_ID = "0123456789abcdef0123456789abcdef"


@pytest.fixture
def initialized_connection(monkeypatch):
    """Stand in for finchvox.pipecat.init(): the processor reads this connection."""
    connection = Connection("http://127.0.0.1:3000", TOKEN)
    monkeypatch.setattr(finchvox.pipecat, "_connection", connection)
    return connection


@pytest.fixture
def mock_setup_info():
    def close_coro_and_return_mock(coro, name=None, context=None):
        coro.close()
        return AsyncMock()

    setup = Mock()
    setup.clock = Mock()
    setup.clock.get_time = Mock(return_value=0)
    setup.task_manager = Mock()
    setup.task_manager.create_task = Mock(side_effect=close_coro_and_return_mock)
    setup.task_manager.cancel_task = AsyncMock()
    setup.observer = None
    setup.enable_tracing = True
    setup.tracing_context = None
    return setup


@pytest.fixture
def capture_logs():
    log_output = StringIO()
    handler_id = logger.add(log_output, format="{message}", level="DEBUG")
    yield log_output
    logger.remove(handler_id)


def conversation_context(trace_id=TRACE_ID):
    span_context = SpanContext(int(trace_id, 16), 1, False, TraceFlags(TraceFlags.SAMPLED))
    return trace.set_span_in_context(NonRecordingSpan(span_context))


def with_conversation(setup, context):
    setup.tracing_context = Mock()
    setup.tracing_context.get_conversation_context = Mock(return_value=context)
    return setup


async def capture_pushed(processor):
    pushed_frames = []

    async def capture_push(frame, direction=FrameDirection.DOWNSTREAM):
        pushed_frames.append((frame, direction))

    processor.push_frame = capture_push
    return pushed_frames


async def deliver_audio(processor, audio=b"\x00" * 1000):
    """Hand the processor one buffered audio part, as the audio buffer does."""
    handler = processor._audio_buffer._event_handlers["on_audio_data"].handlers[0]
    await handler(processor._audio_buffer, audio, 16000, 2)


@pytest.mark.asyncio
async def test_pipeline_continues_when_init_not_called(
    monkeypatch, mock_setup_info, capture_logs
):
    monkeypatch.setattr(finchvox.pipecat, "_connection", None)

    processor = FinchvoxProcessor()
    await processor.setup(mock_setup_info)
    pushed_frames = await capture_pushed(processor)

    start_frame = StartFrame()
    await processor.process_frame(start_frame, FrameDirection.DOWNSTREAM)

    assert len(pushed_frames) == 1
    assert pushed_frames[0][0] is start_frame
    assert processor._disabled is True
    assert "finchvox.pipecat.init() was not called" in capture_logs.getvalue()

    await processor.cleanup()


@pytest.mark.asyncio
async def test_pipeline_continues_when_tracing_disabled(
    initialized_connection, mock_setup_info, capture_logs
):
    mock_setup_info.enable_tracing = False

    processor = FinchvoxProcessor()
    await processor.setup(mock_setup_info)
    pushed_frames = await capture_pushed(processor)

    start_frame = StartFrame()
    await processor.process_frame(start_frame, FrameDirection.DOWNSTREAM)

    assert len(pushed_frames) == 1
    assert pushed_frames[0][0] is start_frame
    assert processor._disabled is True
    assert "FinchvoxProcessor requires tracing to be enabled" in capture_logs.getvalue()

    await processor.cleanup()


@pytest.mark.asyncio
async def test_pipeline_continues_when_finchvox_unreachable(
    monkeypatch, mock_setup_info, capture_logs
):
    monkeypatch.setattr(
        finchvox.pipecat, "_connection", Connection("http://localhost:59999", TOKEN)
    )

    processor = FinchvoxProcessor()
    await processor.setup(mock_setup_info)
    pushed_frames = await capture_pushed(processor)

    start_frame = StartFrame()
    await processor.process_frame(start_frame, FrameDirection.DOWNSTREAM)

    assert len(pushed_frames) == 1
    assert pushed_frames[0][0] is start_frame
    assert processor._disabled is False

    success = await processor._upload_chunk(
        trace_id="test_trace_id",
        chunk_number=0,
        audio_data=b"\x00" * 1000,
        metadata={"sample_rate": 16000, "num_channels": 2},
    )

    assert success is False
    assert "Could not reach Finchvox" in capture_logs.getvalue()
    assert processor._unreachable_warning_shown is True

    log_before = capture_logs.getvalue()
    success = await processor._upload_chunk(
        trace_id="test_trace_id",
        chunk_number=1,
        audio_data=b"\x00" * 1000,
        metadata={"sample_rate": 16000, "num_channels": 2},
    )

    assert success is False
    log_after = capture_logs.getvalue()
    new_logs = log_after[len(log_before) :]
    assert "Could not reach Finchvox" not in new_logs

    await processor.cleanup()


@pytest.mark.asyncio
async def test_end_frame_flows_through_when_disabled(monkeypatch, mock_setup_info):
    monkeypatch.setattr(finchvox.pipecat, "_connection", None)

    processor = FinchvoxProcessor()
    await processor.setup(mock_setup_info)
    pushed_frames = await capture_pushed(processor)

    start_frame = StartFrame()
    await processor.process_frame(start_frame, FrameDirection.DOWNSTREAM)

    end_frame = EndFrame()
    await processor.process_frame(end_frame, FrameDirection.DOWNSTREAM)

    assert len(pushed_frames) == 2
    assert pushed_frames[0][0] is start_frame
    assert pushed_frames[1][0] is end_frame

    await processor.cleanup()


@pytest.mark.asyncio
async def test_parts_without_a_trace_are_skipped_and_nothing_is_completed(
    initialized_connection, mock_setup_info, capture_logs
):
    # No conversation context yet: Pipecat has not started the trace.
    processor = FinchvoxProcessor()
    await processor.setup(mock_setup_info)
    await capture_pushed(processor)
    processor._upload_chunk = AsyncMock(return_value=True)
    processor._complete_recording = AsyncMock()

    await processor.process_frame(StartFrame(), FrameDirection.DOWNSTREAM)
    await deliver_audio(processor)
    await processor.process_frame(EndFrame(), FrameDirection.DOWNSTREAM)

    processor._upload_chunk.assert_not_called()
    processor._complete_recording.assert_not_called()
    assert processor._chunk_counter == 0
    assert "no conversation trace yet" in capture_logs.getvalue()

    await processor.cleanup()


@pytest.mark.asyncio
@pytest.mark.parametrize("end_frame_type", ["end", "cancel"])
async def test_parts_are_put_in_order_then_the_recording_is_completed(
    monkeypatch, mock_setup_info, end_frame_type
):
    from pipecat.frames.frames import CancelFrame

    requests = []

    async def part(request):
        form = await request.post()
        requests.append(
            (
                request.method,
                request.path,
                request.headers.get("Authorization"),
                form["audio"].file.read()[:4],
                form["metadata"],
            )
        )
        return web.Response(status=204)

    async def complete(request):
        requests.append((request.method, request.path, request.headers.get("Authorization")))
        return web.Response(status=204)

    app = web.Application()
    app.router.add_put("/ingest/v1/calls/{trace}/recording/parts/{number}", part)
    app.router.add_post("/ingest/v1/calls/{trace}/recording/complete", complete)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    port = site._server.sockets[0].getsockname()[1]
    monkeypatch.setattr(
        finchvox.pipecat, "_connection", Connection(f"http://127.0.0.1:{port}", TOKEN)
    )
    try:
        processor = FinchvoxProcessor()
        await processor.setup(with_conversation(mock_setup_info, conversation_context()))
        await capture_pushed(processor)
        await processor.process_frame(StartFrame(), FrameDirection.DOWNSTREAM)

        await deliver_audio(processor)
        await deliver_audio(processor)
        # The audio buffer may flush its remainder while stopping; only the
        # completion after the parts matters here.
        end_frame = EndFrame() if end_frame_type == "end" else CancelFrame()
        await processor.process_frame(end_frame, FrameDirection.DOWNSTREAM)
        await processor.cleanup()
    finally:
        await runner.cleanup()

    bearer = f"Bearer {TOKEN}"
    assert requests[0][:4] == (
        "PUT", f"/ingest/v1/calls/{TRACE_ID}/recording/parts/0", bearer, b"RIFF",
    )
    assert requests[1][:3] == ("PUT", f"/ingest/v1/calls/{TRACE_ID}/recording/parts/1", bearer)
    assert requests[-1] == ("POST", f"/ingest/v1/calls/{TRACE_ID}/recording/complete", bearer)
    parts = [item for item in requests if item[0] == "PUT"]
    assert [item[1].rsplit("/", 1)[1] for item in parts] == [str(n) for n in range(len(parts))]
    assert sum(item[0] == "POST" for item in requests) == 1


@pytest.mark.asyncio
async def test_a_failed_complete_never_breaks_the_pipeline(
    monkeypatch, mock_setup_info, capture_logs
):
    monkeypatch.setattr(
        finchvox.pipecat, "_connection", Connection("http://localhost:59999", TOKEN)
    )
    processor = FinchvoxProcessor()
    await processor.setup(with_conversation(mock_setup_info, conversation_context()))
    pushed_frames = await capture_pushed(processor)
    await processor.process_frame(StartFrame(), FrameDirection.DOWNSTREAM)
    await deliver_audio(processor)

    end_frame = EndFrame()
    await asyncio.wait_for(processor.process_frame(end_frame, FrameDirection.DOWNSTREAM), 30)

    assert pushed_frames[-1][0] is end_frame
    assert "Could not finish the Finchvox recording" in capture_logs.getvalue()

    await processor.cleanup()
