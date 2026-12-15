import io
import json
import struct
import wave
from datetime import datetime

import aiohttp
from loguru import logger
from opentelemetry import trace
from pipecat.frames.frames import (
    CancelFrame,
    EndFrame,
    Frame,
    InputAudioRawFrame,
    OutputAudioRawFrame,
    StartFrame,
)
from pipecat.processors.audio.audio_buffer_processor import AudioBufferProcessor
from pipecat.processors.frame_processor import (
    FrameDirection,
    FrameProcessor,
    FrameProcessorSetup,
)

from finchvox.client import Connection


class FinchvoxProcessor(FrameProcessor):
    """Pipecat processor that captures conversation audio and uploads it to Finchvox.

    Place this processor after ``transport.output()`` in your pipeline. It records
    both user and bot audio as stereo WAV parts and uploads each one during the
    call, so a crash keeps the audio already sent. When the pipeline ends it asks
    Finchvox to finish the recording.

    Requires ``finchvox.pipecat.init()`` before the pipeline starts and
    ``enable_tracing=True`` on the ``PipelineWorker``. It uses the same Finchvox
    URL and upload credential as ``init()``.

    Example::

        import finchvox.pipecat

        finchvox.pipecat.init(service_name="my-bot")

        pipeline = Pipeline([
            transport.input(),
            stt,
            llm,
            tts,
            transport.output(),
            finchvox.pipecat.FinchvoxProcessor(),
        ])
    """

    def __init__(
        self,
        chunk_duration_seconds: int = 5,
        sample_rate: int = 16000,
    ):
        """Create a new FinchvoxProcessor.

        Args:
            chunk_duration_seconds: Duration of each audio part uploaded.
            sample_rate: Audio sample rate in Hz.
        """
        super().__init__()
        self._chunk_duration = chunk_duration_seconds
        self._sample_rate = sample_rate
        self._connection: Connection | None = None
        self._recording_trace_id: str | None = None

        self._audio_buffer: AudioBufferProcessor | None = None
        self._disabled = False
        self._unreachable_warning_shown = False
        self._timing_events = []
        self._conversation_start_time: datetime | None = None
        self._chunk_counter = 0
        self._setup_info: FrameProcessorSetup | None = None
        self._tracing_context = None
        self._tracing_enabled: bool | None = None
        self._input_frame_count = 0

    async def setup(self, setup: FrameProcessorSetup):
        await super().setup(setup)
        self._setup_info = setup
        self._tracing_context = setup.tracing_context
        self._tracing_enabled = setup.enable_tracing

    async def process_frame(self, frame: Frame, direction: FrameDirection):
        await super().process_frame(frame, direction)

        if isinstance(frame, StartFrame):
            await self._handle_start_frame(frame)
        elif isinstance(frame, (EndFrame, CancelFrame)):
            await self._handle_end_frame(frame)

        if self._audio_buffer and not self._disabled:
            await self._process_audio_frame(frame, direction)

        await self.push_frame(frame, direction)

    async def _process_audio_frame(self, frame: Frame, direction: FrameDirection):
        if isinstance(
            frame,
            (
                StartFrame,
                InputAudioRawFrame,
                OutputAudioRawFrame,
                EndFrame,
                CancelFrame,
            ),
        ):
            await self._audio_buffer.process_frame(frame, direction)

        if isinstance(frame, InputAudioRawFrame):
            self._input_frame_count += 1
            if self._input_frame_count % 100 == 0:
                user_mb = len(self._audio_buffer._user_audio_buffer) / 1024 / 1024
                bot_mb = len(self._audio_buffer._bot_audio_buffer) / 1024 / 1024
                logger.debug(
                    f"Audio frame #{self._input_frame_count}: "
                    f"user_buffer={user_mb:.2f}MB, "
                    f"bot_buffer={bot_mb:.2f}MB"
                )

    async def _handle_start_frame(self, frame: StartFrame):
        import finchvox.pipecat

        self._connection = finchvox.pipecat.connection()
        if self._connection is None:
            logger.error(
                "finchvox.pipecat.init() was not called before pipeline started. "
                "Call finchvox.pipecat.init(service_name='your-app') early in your application."
            )
            self._disabled = True
            return

        if not self._tracing_enabled:
            logger.error(
                "FinchvoxProcessor requires tracing to be enabled. "
                "Add enable_tracing=True to your PipelineWorker."
            )
            self._disabled = True
            return

        self._audio_buffer = AudioBufferProcessor(
            sample_rate=self._sample_rate,
            num_channels=2,
            buffer_size=320000,
            enable_turn_audio=False,
        )
        self._setup_audio_handler()

        await self._audio_buffer.setup(self._setup_info)

        self._conversation_start_time = datetime.now()
        self._chunk_counter = 0
        self._timing_events = []
        self._input_frame_count = 0

        await self._audio_buffer.start_recording()
        logger.info("FinchvoxProcessor: Started audio recording")

    def _setup_audio_handler(self):
        @self._audio_buffer.event_handler("on_audio_data")
        async def on_audio_data(buffer, audio, sample_rate, num_channels):
            if self._disabled:
                return

            try:
                trace_id = self._get_trace_id()
                if trace_id is None:
                    logger.warning("FinchvoxProcessor: no conversation trace yet; this audio part is not uploaded")
                    return
                self._recording_trace_id = trace_id
                chunk_number = self._chunk_counter
                self._chunk_counter += 1

                timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
                metadata = {
                    "trace_id": trace_id,
                    "chunk_number": chunk_number,
                    "timestamp": timestamp,
                    "sample_rate": sample_rate,
                    "num_channels": num_channels,
                    "channels": {"0": "user", "1": "bot"},
                    "timing_events": self._timing_events,
                    "conversation_start": (
                        self._conversation_start_time.isoformat()
                        if self._conversation_start_time
                        else None
                    ),
                }

                upload_success = await self._upload_chunk(
                    trace_id=trace_id,
                    chunk_number=chunk_number,
                    audio_data=audio,
                    metadata=metadata,
                )

                if upload_success:
                    logger.info(
                        f"Uploaded audio chunk {chunk_number} for trace {trace_id[:8]}... "
                        f"({len(self._timing_events)} timing events)"
                    )
                else:
                    logger.error(
                        f"Failed to upload chunk {chunk_number} for trace {trace_id[:8]}..."
                    )

                if len(self._timing_events) > 100:
                    self._timing_events = self._timing_events[-50:]

            except Exception as e:  # noqa: BLE001 - pipecat event handler: audio capture must never crash the user's pipeline
                logger.exception(f"Failed to process audio chunk: {e}")

    def _get_trace_id(self) -> str | None:
        try:
            conversation_context = self._get_conversation_context()

            if conversation_context:
                span = trace.get_current_span(conversation_context)
                span_context = span.get_span_context()
                if span_context.trace_id != 0:
                    return format(span_context.trace_id, "032x")
        except Exception as e:  # noqa: BLE001 - tracing-context lookup is best-effort and must never crash the user's pipeline
            logger.debug(f"Could not resolve trace id: {e}")

        return None

    def _get_conversation_context(self):
        if self._tracing_context is not None:
            return self._tracing_context.get_conversation_context()
        return None

    async def _upload_chunk(
        self,
        trace_id: str,
        chunk_number: int,
        audio_data: bytes,
        metadata: dict,
    ) -> bool:
        connection = self._connection
        try:
            url = connection.call_url(trace_id, f"recording/parts/{chunk_number}")
            wav_buffer = io.BytesIO()
            with wave.open(wav_buffer, "wb") as wav_file:
                wav_file.setnchannels(metadata["num_channels"])
                wav_file.setsampwidth(2)
                wav_file.setframerate(metadata["sample_rate"])
                wav_file.writeframes(audio_data)

            wav_mb = wav_buffer.tell() / 1024 / 1024
            logger.debug(f"Uploading chunk {chunk_number}: {wav_mb:.2f}MB")

            wav_buffer.seek(0)

            async with aiohttp.ClientSession() as session:
                form = aiohttp.FormData()
                form.add_field(
                    "audio",
                    wav_buffer,
                    filename=f"chunk_{chunk_number:04d}.wav",
                    content_type="audio/wav",
                )
                form.add_field(
                    "metadata",
                    json.dumps(metadata),
                    content_type="application/json",
                )

                async with session.put(
                    url,
                    data=form,
                    headers=connection.headers,
                    timeout=aiohttp.ClientTimeout(total=30),
                ) as response:
                    if response.status == 204:
                        return True
                    else:
                        error_text = await response.text()
                        logger.error(
                            f"Failed to upload chunk {chunk_number}: "
                            f"HTTP {response.status}: {error_text}"
                        )
                        return False

        except aiohttp.ClientConnectorError:
            if not self._unreachable_warning_shown:
                logger.warning(
                    f"Could not reach Finchvox at {connection.url}. "
                    "Is the finchvox server running? (uv run finchvox start)"
                )
                self._unreachable_warning_shown = True
            return False
        except TimeoutError:
            logger.error(f"Timed out uploading audio part {chunk_number} to Finchvox")
            return False
        except (
            aiohttp.ClientError,
            wave.Error,
            struct.error,
            OSError,
            KeyError,
            TypeError,
            ValueError,
        ) as e:
            logger.exception(f"Error uploading audio part {chunk_number} to Finchvox: {e}")
            return False

    async def _handle_end_frame(self, frame: Frame):
        if self._disabled or self._audio_buffer is None:
            return

        await self._audio_buffer.stop_recording()
        logger.info(
            f"FinchvoxProcessor: Stopped audio recording. Captured {self._chunk_counter} chunks "
            f"with {len(self._timing_events)} timing events"
        )
        if self._recording_trace_id is not None:
            await self._complete_recording(self._recording_trace_id)

    async def _complete_recording(self, trace_id: str) -> None:
        """Ask Finchvox to finish the recording now. A part that arrives later is still added."""
        connection = self._connection
        try:
            async with aiohttp.ClientSession() as session, session.post(
                connection.call_url(trace_id, "recording/complete"),
                headers=connection.headers,
                timeout=aiohttp.ClientTimeout(total=30),
            ) as response:
                if response.status != 204:
                    logger.warning(f"Finchvox did not finish the recording: HTTP {response.status}")
        except (aiohttp.ClientError, TimeoutError, OSError) as error:
            logger.warning(f"Could not finish the Finchvox recording: {error}")

    def add_timing_event(self, event_type: str, metadata: dict | None = None):
        event = {
            "type": event_type,
            "timestamp": datetime.now().isoformat(),
            "relative_time": (
                (datetime.now() - self._conversation_start_time).total_seconds()
                if self._conversation_start_time
                else 0
            ),
            "metadata": metadata or {},
        }
        self._timing_events.append(event)
        logger.debug(f"Timing event: {event_type}")
