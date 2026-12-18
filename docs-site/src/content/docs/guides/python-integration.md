---
title: Connect with Python
description: Send a session to Finchvox without redirecting LiveKit Cloud uploads.
---

Use this path if you want the agent to send data to Finchvox while keeping its existing LiveKit Cloud uploads, or if you're recording a terminal call. Leave `LIVEKIT_OBSERVABILITY_URL` unset. Setting it alongside the Python integration can send the same spans to Finchvox twice.

## Install into the agent's environment

From your existing LiveKit Agents Python project:

```sh
uv add "finchvox @ git+https://github.com/Abdo-Eid/finchvox.git@main"
```

Use the Git URL. The Finchvox package on PyPI is the original project, not this fork. Everything goes to the one HTTP port (`3000` by default), so the prebuilt Docker image needs no extra port.

## Point the agent at Finchvox

[Issue an upload credential](../../start/connect/#create-the-first-admin-and-a-key) for the agent's deployment, then set two environment variables in the agent's `.env`. The token below is invented:

```dotenv
FINCHVOX_URL=http://127.0.0.1:3000
FINCHVOX_UPLOAD_TOKEN=k3J9xQ2mT7vB1nZ8aWc4RfUe6HyLd0SpGoXiA5tNjMs
```

`FINCHVOX_URL` defaults to `http://127.0.0.1:3000`. You can also pass `url=` and `token=` to `init()`. At startup the client checks the credential in the background and logs whether Finchvox accepted it, so a wrong token shows up before the first call.

## Add the two hooks

Add `finchvox.livekit.init()` before the session starts, and attach Finchvox's session-end callback to your existing handler:

```python
import finchvox.livekit
from finchvox.livekit import on_session_end
from livekit.agents import JobContext

finchvox.livekit.init(service_name="library-assistant")

@server.rtc_session(on_session_end=on_session_end)
async def entrypoint(ctx: JobContext):
    # Keep your existing session setup here.
    ...
```

The first hook sends traces and Python logs to Finchvox over OTLP/HTTP (`/ingest/otlp/v1/...`). The second sends the session report and any available finished recording to `/ingest/v1/livekit/session-report`, where Finchvox keeps them until the job's traces arrive. A trace does not contain any audio on its own.

## Keep an existing session-end callback

If your agent already has a callback, call `finalize_session()` inside it instead of replacing it:

```python
from finchvox.livekit import finalize_session

async def on_session_end(ctx: JobContext) -> None:
    # Keep your existing end-of-call code here.
    await finalize_session(ctx)
```

`finalize_session()` returns `True` when Finchvox accepted the upload and `False` otherwise; it never raises. Use `await finalize_session(ctx, audio_path="./recordings/call.ogg")` to attach your own finalized recording. If Finchvox runs elsewhere, set `FINCHVOX_URL` or pass `url=` to `init()`. To flush traces yourself, call `finchvox.livekit.flush()`.

## Record what your agent confirms

To count something only your code knows, such as an order the till accepted, record a measurement where it becomes true, inside a tool or `on_session_end`:

```python
from finchvox.livekit import record_measurement

record_measurement("booking_confirmed", 1, id=order.id, labels={"branch": "nasr-city"})
```

It returns `False` and logs a warning instead of raising when the measurement breaks a rule or no span is recording. The same event works without this package. See [Count what your agent confirms](../label-and-measure/#count-what-your-agent-confirms) for the rules and the questions to ask.

## Pipecat and other frameworks

Pipecat uses `finchvox.pipecat.init(service_name, *, url=None, token=None, ...)` and `finchvox.pipecat.FinchvoxProcessor()`; see [Pipecat compatibility](../../reference/pipecat/). A framework with its own OpenTelemetry exporter needs no Finchvox package: set the three `OTEL_EXPORTER_OTLP_*` variables from [Connect a LiveKit agent](../../start/connect/#send-your-first-call).

## Record room audio

With the Python hooks, you can enable audio and transcript in a self-hosted LiveKit room without asking the SDK to export its own traces and logs. Finchvox's Python exporter handles those separately:

```python
await session.start(
    agent=Assistant(),
    room=ctx.room,
    record={"audio": True, "transcript": True, "traces": False, "logs": False},
)
```

On LiveKit Cloud, `record=True` can also send audio and transcripts to Cloud. `record=False` disables the SDK's session recording and observability uploads. Finchvox’s separate callback can still build and send a report with conversation history; it can also attach a recording you made locally through `finalize_session(ctx, audio_path=...)`. These settings don't change where your call media or models run.

## Verify a local copy alongside LiveKit Cloud

Keep your existing Cloud observability and recording settings, and leave `LIVEKIT_OBSERVABILITY_URL` unset. Make a test call with synthetic content and let the agent finish shutting down. Open the call in both Finchvox and LiveKit Cloud and check the evidence you expect in each: the trace, transcript, and recording if you enabled it. Seeing the call in one tool does not confirm that the other received its own copy.

## Decide what to capture

Log capture and span content are on by default. Use `capture_logs=False` to turn off Finchvox's Python log export, or `allow_pii=False` to omit LiveKit conversation content from exported spans. Without `allow_pii`, LiveKit's `LIVEKIT_TELEMETRY_ALLOW_PII=0` does the same. Neither redacts logs, session reports, or recordings. You can also pass `metadata` to `finchvox.livekit.init()` to add attributes to every span. Keys named `finchvox.label.<key>`, such as `{"finchvox.label.prompt_version": "3"}`, become [labels](../label-and-measure/#label-calls) that analysis can group by; other keys stay plain span attributes. See [Data and privacy](../../reference/data-and-privacy/) before using a real call, or look up the [session upload endpoints](../../reference/livekit-capture/#python-exporter-and-session-uploads).
