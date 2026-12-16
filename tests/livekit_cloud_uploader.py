"""Drives the installed LiveKit SDK's own observability uploaders against a URL.

Run as a separate process by tests/test_livekit_observability_url.py: LiveKit's
setup installs global OpenTelemetry providers, which must not leak into other
tests. It follows a real job's order: spans and logs during the call, the
recording upload at session end, then LiveKit's per-job flush. A tool records a
Finchvox measurement with the OpenTelemetry API alone, as an agent on this path would.

Nothing is patched. The SDK signs its own LiveKit JWT from LIVEKIT_API_KEY and
LIVEKIT_API_SECRET and sends it as an Authorization header, which Finchvox
cannot verify and ignores. The deployment's upload credential travels in the
LIVEKIT_OBSERVABILITY_URL path instead, so paths, payloads, headers, and upload
order are all the SDK's own.

Args: job_id audio_path [prompt_version]. Set LIVEKIT_OBSERVABILITY_URL (and the
LiveKit API key and secret) in the environment. With a prompt version, the script
first does what the top of an agent.py can do to label its calls in code: give
LiveKit a tracer provider whose metadata carries finchvox.label.prompt_version.
"""

import asyncio
import logging
import sys
import time
from pathlib import Path

import aiohttp
from livekit.agents import AgentSession, llm
from livekit.agents.job import _observability_url
from livekit.agents.observability import Tagger
from livekit.agents.telemetry import traces
from livekit.agents.voice.report import SessionReport
from opentelemetry import metrics
from opentelemetry import trace as otel_trace

job_id, audio_path = sys.argv[1], Path(sys.argv[2])
if len(sys.argv) > 3:
    from livekit.agents.telemetry import set_tracer_provider
    from opentelemetry.sdk.resources import Resource
    from opentelemetry.sdk.trace import TracerProvider

    # Before LiveKit prepares the job, so it adopts this provider and attaches its own uploader.
    set_tracer_provider(
        TracerProvider(resource=Resource.create({"service.name": "kebab-voice"})),
        metadata={"finchvox.label.prompt_version": sys.argv[3]},
    )
url = _observability_url("ws://example.invalid")
assert url is not None
room_id = "RM_compat"


traces._setup_cloud_tracer(room_id=room_id, job_id=job_id, observability_url=url)

with (
    traces.tracer.start_as_current_span("agent_session"),
    traces.tracer.start_as_current_span("agent_turn"),
):
    logging.getLogger("compat-agent").warning("hello from the agent")
    with traces.tracer.start_as_current_span("function_tool", attributes={"lk.function_tool.name": "place_order"}):
        # What an agent on this path writes, with only the OpenTelemetry API.
        otel_trace.get_current_span().add_event("finchvox.measurement", {
            "finchvox.measurement.name": "booking_confirmed",
            "finchvox.measurement.value": 1,
            "finchvox.measurement.id": "R17:O301",
            "finchvox.label.branch": "nasr-city",
        })
logging.getLogger("compat-agent").warning("outside an active span")
metrics.get_meter("finchvox-compat").create_counter("finchvox.compat.measurement").add(1)


async def end_session() -> None:
    chat = llm.ChatContext()
    chat.add_message(role="user", content="hello")
    chat.add_message(role="user", content="مرحبا")
    chat.add_message(role="assistant", content="hi there")
    session = AgentSession(vad=None)
    session._opts.recording_options = {
        "audio": True,
        "traces": True,
        "logs": True,
        "transcript": True,
    }
    now = time.time()
    report = SessionReport(
        job_id=job_id,
        room_id=room_id,
        room="compat-room",
        options=session._opts,
        events=[],
        chat_history=chat,
        audio_recording_path=audio_path,
        audio_recording_started_at=now - 5,
        duration=5.0,
        started_at=now - 5,
    )
    async with aiohttp.ClientSession() as http:
        await traces._upload_session_report(
            agent_name="compat",
            observability_url=url,
            report=report,
            tagger=Tagger(),
            http_session=http,
        )


asyncio.run(end_session())
traces._shutdown_telemetry(job_id)
print("uploaded")
