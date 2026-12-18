---
title: Connect a LiveKit agent
description: Create the first admin, issue an upload credential, and send calls from a LiveKit agent, the Python integration, or any OpenTelemetry exporter.
prev: true
next: true
---

Finchvox only accepts calls from an agent that holds its own **upload key** (in the reference pages, an *upload credential*): a secret that goes at the end of the agent's upload address. Each place that runs agents gets its own key, for example `production` and `testing`, and their calls stay separate. Setting it up has two steps: create the first admin and a key, then give the key to the agent.

## Create the first admin and a key

1. Start Finchvox. The first start prints a one-time setup link, valid for one hour, and opens it in your browser when Finchvox runs on this computer. With Docker, copy the link from `docker logs finchvox`. If it expires, restart Finchvox for a new one. On a server whose logs others can read, [name the first admin in the configuration](../../reference/settings/#create-the-first-admin-from-the-configuration) instead.
2. On **Create first admin**, the setup code is already filled in. Pick an account name and a password of 15 to 128 characters. Finchvox signs you in and opens **Connect your first agent**.
3. Choose **Create key**. Finchvox shows the LiveKit setting once, with your address and key filled in; the settings for Pipecat and other OpenTelemetry exporters are under **Using Pipecat or another OpenTelemetry framework?**. Copy them now.

The key belongs to an agent named `my-agent`. Leave the page open: **Waiting for your first call** changes to a link when the agent's first call arrives. To add more agents, such as `worker-a`, use **Add an agent** in **Settings → Team**. With Finchvox stopped, `finchvox accounts issue-uploader worker-a` prints the same settings in the terminal.

Sign-in lasts 30 days in each browser. Signing out, a password reset, or removing a teammate ends it at once.

## Send your first call

Here is the text Finchvox shows. The token below is invented for this page; yours is different and secret:

```text
LiveKit Agents (no code change):
  LIVEKIT_OBSERVABILITY_URL=http://127.0.0.1:3000/ingest/livekit/k3J9xQ2mT7vB1nZ8aWc4RfUe6HyLd0SpGoXiA5tNjMs

Python integration (Pipecat, or LiveKit via finchvox.livekit.init):
  FINCHVOX_URL=http://127.0.0.1:3000
  FINCHVOX_UPLOAD_TOKEN=k3J9xQ2mT7vB1nZ8aWc4RfUe6HyLd0SpGoXiA5tNjMs

Any OpenTelemetry exporter (OTLP/HTTP, protobuf):
  OTEL_EXPORTER_OTLP_ENDPOINT=http://127.0.0.1:3000/ingest/otlp
  OTEL_EXPORTER_OTLP_PROTOCOL=http/protobuf
  OTEL_EXPORTER_OTLP_HEADERS=Authorization=Bearer%20k3J9xQ2mT7vB1nZ8aWc4RfUe6HyLd0SpGoXiA5tNjMs
```

Pick one:

- **LiveKit Agents, no code change.** Put the `LIVEKIT_OBSERVABILITY_URL` line in the agent's `.env` or environment and restart the agent. The LiveKit SDK adds `/observability/...` to this address, and Finchvox reads the credential from the path. The SDK cannot send a Finchvox header, so its own LiveKit token is ignored. No relay is needed. See [redirected SDK uploads](../../reference/livekit-capture/#redirected-sdk-uploads).
- **Python integration.** Set `FINCHVOX_URL` and `FINCHVOX_UPLOAD_TOKEN`, then call `finchvox.livekit.init()` (or `finchvox.pipecat.init()`). Use this to keep LiveKit Cloud's own uploads too. See [Connect with Python](../../guides/python-integration/).
- **Any OpenTelemetry exporter.** Set the three `OTEL_` variables. Any framework that exports OpenTelemetry then sends traces and logs to Finchvox without Finchvox code. Finchvox accepts protobuf over HTTP (`http/protobuf`).

:::caution[Redirecting replaces the LiveKit Cloud upload]
While `LIVEKIT_OBSERVABILITY_URL` is set, LiveKit Cloud's dashboard does not receive a second copy. The call's media and model requests still go where you configured them. To keep a Cloud copy, use the Python integration. Don't use both at once: spans can arrive twice.
:::

The two LiveKit routes send the same call, with these differences:

| | No code change | Python integration |
|---|---|---|
| LiveKit Cloud keeps its copy | No | Yes |
| Audio | When `record` allows audio | When `record` allows audio |
| Transcript | When `record` allows transcripts | Always, so you can keep transcripts out of Cloud and still replay them here |
| Interim transcripts (the recognizer's in-progress guesses, in the session report) | Not sent | Stored, not shown yet |
| Conversation content in traces | Kept, unless LiveKit redaction is on for the project | Kept, unless `allow_pii=False` or `LIVEKIT_TELEMETRY_ALLOW_PII=0` |
| **Environment** tab (OS, Python and package versions) | Empty | Filled |

## Enable recording and traces

On LiveKit Cloud, enable Agent observability in the project. The agent's `record` option cannot override a project-wide off setting. On self-hosted LiveKit, turn recording on in the `session.start()` call instead of relying on a Cloud project setting:

```python
await session.start(agent=Assistant(), room=ctx.room, record=True)
```

Even if you're only checking the transcript, keep traces enabled: Finchvox uses them to attach the session report and audio to the right call.

Start with a test call. Finchvox can receive unredacted audio and transcripts; see [Data and privacy](../../reference/data-and-privacy/#what-goes-to-livekit-cloud) before recording real calls.

## Make and end a call

Restart the agent so it picks up the variables. Join a room using your usual client, exchange a short test turn, then end the call so the SDK can send the recording. Sign in to Finchvox, open **Sessions**, and look for the new call.

If the agent runs in a container, `127.0.0.1` points to that container, not the host. A container reaching Finchvox counts as network access, so Finchvox needs an HTTPS origin whose name the agent uses. See [Docker networking](../../examples/docker/#connect-your-agent).

If the agent cannot reach Finchvox or the credential is wrong, the Python integration logs the result at startup (it calls `GET /ingest/v1/whoami`). For the LiveKit no-code route, see [Troubleshooting](../../guides/troubleshooting/#no-session-appears).

:::note[SDK compatibility]
LiveKit doesn't document `LIVEKIT_OBSERVABILITY_URL` as a third-party upload interface. Finchvox tests the installed SDK's uploaders, but the setting or upload formats could change in a future release. Use the [Python integration](../../guides/python-integration/) for a separate copy through documented SDK hooks.
:::

See [what the SDK uploads and how recordings attach to calls](../../reference/livekit-capture/#redirected-sdk-uploads).
