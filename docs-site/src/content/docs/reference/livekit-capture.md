---
title: LiveKit capture and uploads
description: Look up the collector endpoints, how reports and recordings attach to calls, and what Finchvox displays.
---

Finchvox supports LiveKit Agents for Python 1.8.9 and newer. The repository lockfile uses LiveKit Agents 1.9.1, which requires LiveKit API and Protocol 2.x. Choose [redirected SDK uploads](../../start/connect/) for an existing room agent or the [Python integration](../../guides/python-integration/) to send Finchvox a separate copy. Don't use both: the same trace steps can arrive twice.

## Redirected SDK uploads

Set `LIVEKIT_OBSERVABILITY_URL` to the Finchvox HTTP address, `http://localhost:3000` by default. This redirects the SDK's observability uploads, not its media or model requests. There is no need to open the separate gRPC port for this route.

| SDK upload | HTTP POST path | What Finchvox does |
|---|---|---|
| Traces | `/observability/traces/otlp/v0` | Stores the steps LiveKit records for each call (spans). |
| Logs | `/observability/logs/otlp/v0` | Associates logs with a call by trace ID or LiveKit job ID when available. |
| Session report and recording | `/observability/recordings/v0` | Reads the summary, conversation history, and any audio; saves them for attachment to the call. |
| Metrics | `/observability/metrics/otlp/v0` | Reports that raw data points were not stored. Replay metrics come from spans and the session report. |

Finchvox does not check or store the authorization token LiveKit sends. The token is not access control for Finchvox. Keep the collector on a trusted interface; see [Data and privacy](../data-and-privacy/).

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
When you redirect the upload, Finchvox stores the audio and transcript it receives as-is. Neither the Cloud project setting nor `record={"redaction": True}` masks them in local replay or exports. See [Data and privacy](../data-and-privacy/#what-goes-to-livekit-cloud).
:::

Terminal recording uses two switches: `lk agent console --record` writes a local audio file, and `record=True` enables the SDK upload. See the [terminal example](../../examples/terminal-recording/).

## Python exporter and session uploads

`init_livekit()` sends traces and, by default, Python logs to `localhost:4317` using OpenTelemetry's gRPC protocol. The session-end hook builds a `SessionReport` with LiveKit's final conversation, events, usage, and recording metadata. It sends queued traces and logs before uploading the report and finished audio over HTTP, then schedules one more send for spans that end during shutdown. Errors are logged without interrupting shutdown.

For report and recording uploads, the Python integration waits up to three seconds to connect and five seconds for a response once the request has been sent. These limits apply to each HTTP attempt and allow a large recording more time to upload. LiveKit's Finchvox trace and log exporters use a separate one-second gRPC deadline per batch. Export errors can still appear in local agent logs, but are not sent back to Finchvox by its own log exporter.

| Artifact | HTTP POST path |
|---|---|
| Report matched by a unique LiveKit job ID | `/collector/livekit/report` |
| Report for a known trace | `/collector/livekit/{trace_id}/report` |
| Final recording for a known trace | `/collector/livekit/{trace_id}/audio` |

The HTTP address defaults to port `3000` on the same host as the gRPC address. A custom `http_endpoint=` also controls where the Environment tab's data is sent. `finalize_session()` returns the resolved trace ID or `None` on failure; `upload_session_artifacts()` can send a custom report or attach audio to a known trace. Finchvox looks up the job in its saved call catalog. If a report cannot be matched, [flush and retry with a trace ID](../../guides/troubleshooting/#the-python-report-upload-returns-404).

Audio is separate from a trace. A successful upload to the trace-ID audio endpoint confirms that the recording was saved to the [configured store](../settings/#where-recordings-are-stored). Replay can serve it once the trace is visible. The callback uploads the file named by `audio_recording_path` when it exists. To attach your own recording, pass `audio_path=` to `finalize_session()`. For a different file, the SDK's recording start does not apply, so replay falls back to the start of the trace. If you replace a recording using separate uploads, send the new report before uploading the new audio. Finchvox reads the current report before writing the recording to storage. A later report does not change that recording's playback start. Supported formats: WAV, MP3, OGG, FLAC, Opus, WebM, and M4A.

For application messages to appear in a replay with the Python exporter, emit them through Python's `logging` module rather than `print()`. Logs emitted while a LiveKit span is active carry its identifiers; without a usable identifier, a log may not be assignable to a session. If you're inspecting an OpenTelemetry export response, check its partial-success fields for rejected records, even when the request succeeded.

## What Finchvox shows

The trace groups SDK events by session, user turn, and agent turn. For example, `user_turn` can contain `user_speaking` and `eou_detection`; `agent_turn` can contain `llm_request`, `function_tool`, and `tts_request`. Finchvox also understands model fallback spans, streaming speech output, handoffs (`update_agent`), event loop stalls, answering-machine detection, and room connection and audio-track waits. Turn on **Show all spans** to inspect routine lifecycle steps such as `job_entrypoint`, `on_enter`, and `session_close` that the default view hides unless they fail.

The Metrics tab can show end-to-end response time, transcription and end-of-turn delay, time to the language model's first output, time to the first synthesized audio, and job dispatch delay. If the SDK provides them, it also lists event loop stalls and per-model usage (tokens, characters, or audio seconds). The trace inspector can show tool arguments and results, interruption state, speech and generation IDs, exceptions, provider names, and job and room identifiers. Which data is available depends on the SDK, model, and recording settings.

For SDK details, see LiveKit's guides to [tracing](https://docs.livekit.io/deploy/observability/tracing/) and [session reports](https://docs.livekit.io/deploy/observability/data/).
