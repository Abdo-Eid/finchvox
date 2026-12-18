---
title: LiveKit capture and uploads
description: Look up the upload routes, how reports and recordings attach to calls, and what Finchvox displays.
---

Finchvox supports LiveKit Agents for Python 1.8.9 and newer. The repository lockfile uses LiveKit Agents 1.9.1, which requires LiveKit API and Protocol 2.x. Choose [redirected SDK uploads](../../start/connect/) for an existing room agent or the [Python integration](../../guides/python-integration/) to send Finchvox a separate copy. Don't use both: the same trace steps can arrive twice.

## Send calls to Finchvox

Every upload goes to the one Finchvox listener (`http://127.0.0.1:3000` by default) under `/ingest`. There is no separate gRPC port, and the older `/collector/*` and bare `/observability/*` routes are gone. Each request needs an upload credential for a deployment; [issue one in Settings → Team](../settings/#let-a-deployment-send-calls). Finchvox takes the deployment from the credential, so two deployments that send the same trace or job IDs stay separate. A missing or wrong credential gets `401` before the body is read.

| Route | What it carries |
|---|---|
| `POST /ingest/otlp/v1/traces`, `/logs`, `/metrics` | Standard OTLP/HTTP in protobuf, optionally gzip. Send `Authorization: Bearer <token>`. Metrics are accepted but raw data points are not stored. |
| `PUT /ingest/v1/calls/{trace_id}/environment` | The Environment tab's JSON (OS, Python and package versions). |
| `PUT /ingest/v1/calls/{trace_id}/recording` | A whole finished recording. |
| `PUT /ingest/v1/calls/{trace_id}/recording/parts/{n}` | One numbered WAV part, sent during the call. |
| `POST /ingest/v1/calls/{trace_id}/recording/complete` | Finish the parts now, instead of waiting for the idle timer. |
| `GET /ingest/v1/whoami` | Returns the deployment name for the credential, so a worker can check it at startup. |
| `POST /ingest/v1/livekit/session-report` | A LiveKit `SessionReport` (JSON) and its recording from the Python integration. |
| `/ingest/livekit/<token>/observability/...` | The LiveKit SDK's own uploads (below). |

For example, any OpenTelemetry exporter works with three variables. The token is invented here:

```dotenv
OTEL_EXPORTER_OTLP_ENDPOINT=http://127.0.0.1:3000/ingest/otlp
OTEL_EXPORTER_OTLP_PROTOCOL=http/protobuf
OTEL_EXPORTER_OTLP_HEADERS=Authorization=Bearer%20k3J9xQ2mT7vB1nZ8aWc4RfUe6HyLd0SpGoXiA5tNjMs
```

## Name each release

[Analysis](../analysis/) compares releases by `service_version`, which Finchvox reads from OpenTelemetry's standard `service.version` resource attribute. Let the build set it from the commit, so every deploy is named with no manual bump. Set OpenTelemetry's standard variable in the Dockerfile, a compose file or a deployment manifest; it works with redirected SDK uploads and with the Python integration:

```dockerfile
ARG GIT_SHA=dev
ENV OTEL_RESOURCE_ATTRIBUTES=service.version=${GIT_SHA}
```

Build with `docker build --build-arg GIT_SHA=$(git rev-parse --short HEAD) ...` and tag the image with the same value, so a rollback to an older image brings back its own release. This is the on-premises counterpart of LiveKit Cloud's deploy versions, and the [example's Dockerfile](https://github.com/Abdo-Eid/finchvox/blob/main/examples/livekit/Dockerfile) does it.

For names you choose in code, such as a prompt version, use a [label](../../guides/label-and-measure/#label-calls) instead: `metadata={"finchvox.label.prompt_version": "3"}`, in `finchvox.livekit.init()` or in LiveKit's own `set_tracer_provider()` at the top of `agent.py`. On redirected SDK uploads, give that provider a resource with your service name; without one, LiveKit names the service `livekit-agents`. The [no-package example](https://github.com/Abdo-Eid/finchvox/blob/main/examples/livekit/agent_no_package.py) shows it.

## Redirected SDK uploads

Set `LIVEKIT_OBSERVABILITY_URL` to `<origin>/ingest/livekit/<token>`, for example `http://127.0.0.1:3000/ingest/livekit/k3J9xQ2mT7vB1nZ8aWc4RfUe6HyLd0SpGoXiA5tNjMs` (invented token). This redirects the SDK's observability uploads, not its media or model requests. The SDK appends `/observability/...` to that base URL:

| SDK upload | HTTP POST path the SDK calls | What Finchvox does |
|---|---|---|
| Traces | `/ingest/livekit/<token>/observability/traces/otlp/v0` | Stores the steps LiveKit records for each call (spans). |
| Logs | `.../observability/logs/otlp/v0` | Associates logs with a call by trace ID or LiveKit job ID when available. |
| Session report and recording | `.../observability/recordings/v0` | Reads the summary, conversation history, and any audio; queues them for attachment to the call. |
| Metrics | `.../observability/metrics/otlp/v0` | Reports that raw data points were not stored. Replay metrics come from spans and the session report. |

The LiveKit SDK cannot send a Finchvox header, so Finchvox reads the credential from the path. It ignores the LiveKit token the SDK sends in its `Authorization` header. Finchvox removes the token from the path before routing and before access logging, and it redacts a malformed path credential from the access log. Treat the URL as a secret anyway: do not paste it into tickets or screenshots. No relay or reverse proxy is needed to add the credential.

Use one credential per deployment. Issuing a replacement or revoking it invalidates the old credential on later requests, and evidence already accepted stays with that deployment. Verify traces, logs, transcript, and playable audio from a completed synthetic call. A recording response of `202` confirms queuing; check the replay to confirm it attached. Try an outage and retry before switching real calls; restoring the previous worker environment and restarting rolls back redirection.

### How recordings match calls

LiveKit can send the recording before the last trace batch. If the recording arrives before its matching trace, it waits:

```text
Recording saved (202 Accepted)
             |
             v
Waiting for one matching trace
             |
             v
Recording attached and playable
```

Finchvox matches the LiveKit job ID using spans it accepted. A trace that contains only shutdown steps cannot serve as the main trace for an upload. It can join the call when accepted evidence supplies the job ID and identifies one matching call. If multiple call traces match, the upload stays pending. A malformed recording report gets `400`; later valid uploads can still attach.

Pending uploads wait on local disk and survive restarts. Repeating the same report and audio gets `202`. Changing either while the previous upload for that job is pending gets `409`; the queued copy stays in place. Temporary storage failures while saving a new upload get `503`. By default, the queue holds up to eight uploads and expires unmatched uploads after 24 hours. A new upload gets `507` when the queue is full. See the [maintenance settings](../settings/#configuration-reference) to change these limits. Keep traces enabled even if you only want the transcript and playback.

If audio is unavailable in replay and Finchvox can find an upload for the trace's job, the player says whether it is waiting for a match, retrying attachment, or the attachment worker has stopped. Reload after the trace arrives. If Finchvox has no matching upload to show, the player says no recording is available; that doesn't tell you whether the agent sent one.

### Choose what LiveKit uploads

Use the project's recording setting on LiveKit Cloud or set `record=` on `session.start()` in your agent. A self-hosted LiveKit server has no Cloud project setting to fall back to. With redirected uploads, `record=True` enables recording and upload; a dictionary lets you select what to send. For example, `record={"audio": False}` omits audio. The Python exporter's `allow_pii` flag does not apply to redirected SDK uploads.

:::caution[LiveKit Cloud redaction does not apply to local recordings]
When you redirect the upload, Finchvox stores the audio and transcript it receives as-is. Neither the Cloud project setting nor `record={"redaction": True}` masks them in local replay or exports. LiveKit's masking runs on LiveKit Cloud's servers after upload, so the agent sends the full transcript and audio and leaves the masking to whichever server stores them. When an upload says the job asked for redaction, Finchvox stores it and logs a warning: `LiveKit job ... asked for PII redaction, but Finchvox stores the transcript and recording as received`.

Redaction does remove the trace content LiveKit marks as private (`lk.pii.*`) before it leaves the agent, on this path too. `allow_pii=False` doesn't: LiveKit restores that content for its own uploader, which redirected uploads use. To keep transcripts and audio out of Finchvox altogether, start the session with `record={"transcript": False, "audio": False}`. Analysis still works: timings, models, tools, measurements and labels don't need them. See [Data and privacy](../data-and-privacy/#what-goes-to-livekit-cloud).
:::

Terminal recording uses two switches: `lk agent console --record` writes a local audio file, and `record=True` enables the SDK upload. See the [terminal example](../../examples/terminal-recording/).

## Python exporter and session uploads

`finchvox.livekit.init()` sends traces and, by default, Python logs to `<FINCHVOX_URL>/ingest/otlp/v1/traces` and `/logs` over OTLP/HTTP, with the credential in `FINCHVOX_UPLOAD_TOKEN`. The session-end hook builds a `SessionReport` with LiveKit's final conversation, events, usage, and recording metadata. It sends queued traces and logs before uploading the report and finished audio, then schedules one more send for spans that end during shutdown. Errors are logged without interrupting shutdown. At startup the client also checks the credential in the background (`GET /ingest/v1/whoami`) and logs whether Finchvox accepted it.

The report and recording go in one request:

| Artifact | HTTP path |
|---|---|
| Report and recording | `POST /ingest/v1/livekit/session-report` (multipart: `report` as JSON, optional `audio`) |
| Environment tab data | `PUT /ingest/v1/calls/{trace_id}/environment` |

For the report upload, the Python integration waits up to three seconds to connect and five seconds for a response once the request has been sent. These limits apply to each attempt and allow a large recording more time to upload. The trace and log exporters use a separate one-second deadline per batch. Export errors can still appear in local agent logs, but are not sent back to Finchvox by its own log exporter.

Finchvox queues the report and recording until the job's traces arrive, exactly like the SDK's own upload, and matches them by LiveKit job ID within the credential's deployment. The request returns `202` once the upload is saved, never `404` for a missing trace, and takes no trace ID. See [how recordings match calls](#how-recordings-match-calls). `finalize_session(ctx)` returns `True` when Finchvox accepted the upload and `False` otherwise; `upload_session_artifacts(report, audio_path=..., url=..., token=...)` sends a custom report or recording and returns nothing.

Audio is separate from a trace. The callback uploads the file named by `audio_recording_path` when it exists. To attach your own recording, pass `audio_path=` to `finalize_session()`. For a different file, the SDK's recording start does not apply, so replay falls back to the start of the trace. Finchvox reads the current report before writing the recording to the [configured store](../settings/#where-recordings-are-stored). A later report does not change that recording's playback start. Supported formats: WAV, MP3, OGG, FLAC, Opus, WebM, and M4A.

For application messages to appear in a replay with the Python exporter, emit them through Python's `logging` module rather than `print()`. Logs emitted while a LiveKit span is active carry its identifiers; without a usable identifier, a log may not be assignable to a session. If you're inspecting an OpenTelemetry export response, check its partial-success fields for rejected records, even when the request succeeded.

## What Finchvox shows

The trace groups SDK events by session, user turn, and agent turn. For example, `user_turn` can contain `user_speaking` and `eou_detection`; `agent_turn` can contain `llm_request`, `function_tool`, and `tts_request`. Finchvox also understands model fallback spans, streaming speech output, handoffs (`update_agent`), event loop stalls, answering-machine detection, and room connection and audio-track waits. Turn on **Show all spans** to inspect routine lifecycle steps such as `job_entrypoint`, `on_enter`, and `session_close` that the default view hides unless they fail.

The Metrics tab can show end-to-end response time, transcription and end-of-turn delay, time to the language model's first output, time to the first synthesized audio, and job dispatch delay. If the SDK provides them, it also lists event loop stalls and per-model usage (tokens, characters, or audio seconds). The trace inspector can show tool arguments and results, interruption state, speech and generation IDs, exceptions, provider names, and job and room identifiers. Which data is available depends on the SDK, model, and recording settings.

Replay displays Arabic text right to left in transcript messages, tool content, and logs. Each field uses its own text direction, so an Arabic message can sit next to an English one on the same timeline.

For SDK details, see LiveKit's guides to [tracing](https://docs.livekit.io/deploy/observability/tracing/) and [session reports](https://docs.livekit.io/deploy/observability/data/).
