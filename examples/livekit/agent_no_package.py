"""The same agent as agent.py with no Finchvox code: LiveKit's own uploader sends the call.

Set LIVEKIT_OBSERVABILITY_URL to the LiveKit address Finchvox shows for a deployment
(Settings -> Team), for example http://127.0.0.1:3000/ingest/livekit/<upload key>.
While it is set, LiveKit Cloud's dashboard doesn't get a copy; agent.py keeps one.
"""

from dotenv import load_dotenv
from livekit.agents import Agent, AgentServer, AgentSession, JobContext, inference
from livekit.agents.telemetry import set_tracer_provider
from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace import TracerProvider

load_dotenv()

# Label every call in code, kept in git with the prompt: Finchvox groups by
# finchvox.label.<key> metadata as labels.<key>, for example to compare prompt
# versions. LiveKit adopts this provider and keeps uploading through
# LIVEKIT_OBSERVABILITY_URL. The release itself comes from the build: the
# Dockerfile stamps the commit as service.version.
set_tracer_provider(
    TracerProvider(resource=Resource.create({"service.name": "livekit-agents"})),
    metadata={"finchvox.label.prompt_version": "1"},
)


class VoiceAgent(Agent):
    def __init__(self) -> None:
        super().__init__(
            instructions="You are a helpful voice assistant. Keep responses brief and conversational.",
            stt=inference.STT(model="deepgram/nova-3"),
            llm=inference.LLM(model="google/gemma-4-31b-it"),
            tts=inference.TTS(model="cartesia/sonic-3"),
        )

    async def on_enter(self):
        self.session.generate_reply(instructions="Greet the user warmly.")


server = AgentServer()


@server.rtc_session()
async def entrypoint(ctx: JobContext):
    # AgentSession uses LiveKit's bundled Silero VAD by default.
    session = AgentSession()
    await session.start(agent=VoiceAgent(), room=ctx.room)


# Launch with `python -m livekit.agents start agent_no_package.py` or `lk agent dev`.
