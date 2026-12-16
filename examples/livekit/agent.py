import finchvox.livekit
from dotenv import load_dotenv
from finchvox.livekit import on_session_end
from livekit.agents import Agent, AgentServer, AgentSession, JobContext, inference

load_dotenv()

# Finchvox line 1: send traces and logs to Finchvox. Reads FINCHVOX_URL and
# FINCHVOX_UPLOAD_TOKEN (Finchvox: Settings -> Team). Setting
# LIVEKIT_OBSERVABILITY_URL instead needs no Finchvox code at all.
# The release comes from the build: the Dockerfile stamps the commit as
# service.version. finchvox.label.<key> metadata labels every call in code, so
# Finchvox can group by it, for example to compare prompt versions.
finchvox.livekit.init(
    service_name="livekit-agent",
    metadata={"finchvox.label.prompt_version": "1"},
    allow_pii=True,  # Local replay: transcript/tool/response content is visible.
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


# Finchvox line 2: when the session ends, send its report and recording too.
@server.rtc_session(on_session_end=on_session_end)
async def entrypoint(ctx: JobContext):
    # AgentSession uses LiveKit's bundled Silero VAD by default.
    session = AgentSession()
    await session.start(agent=VoiceAgent(), room=ctx.room)


# Launch with `python -m livekit.agents start agent.py` or `lk agent dev`.
# The legacy cli.run_app()/`python agent.py dev` interface is deprecated.
