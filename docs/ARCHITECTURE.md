# Finchvox architecture

This is a map of the current code for contributors. It follows one LiveKit call from the agent to replay. For setup, see [LiveKit capture and uploads](../docs-site/src/content/docs/reference/livekit-capture.md).

```text
Call:     Caller <--> LiveKit media server <--> LiveKit agent
Capture:  LiveKit agent --> Finchvox collector --> session files
Replay:   Browser <-- Finchvox read API <-- session files
```

## Capture the call

Finchvox is not in the media path. It receives what the agent sends, not the audio packets going between the caller and LiveKit. [The server](../src/finchvox/server.py) runs the web app and both collector interfaces in one process.

The agent sends logs and traces. A trace groups timed steps, called spans, such as a model request. It does not contain playable audio. At the end of a call the agent can also send a `SessionReport`, with details such as conversation history and usage, and a finished recording. [Redirected SDK uploads](../src/finchvox/collector/observability_routes.py) send everything over HTTP.

The Python integration can send a local copy without replacing Cloud uploads. [`init_livekit()`](../src/finchvox/__init__.py#L282) sets up traces and optional logs over gRPC. During `on_session_end`, [`finalize_session()`](../src/finchvox/livekit.py#L149) flushes those exports, then sends the report and any available recording over HTTP.

## Match and store the evidence

The trace ID identifies the group of timed steps and names the session folder, `<data-dir>/sessions/<trace-id>/`. Traces and logs are stored as JSONL (one JSON record per line). The report and recording are separate files, such as `livekit_report.json` and `audio.ogg`. The [session list](../src/finchvox/session_repository.py) reads saved sessions before slicing the requested page; there is no database index.

The LiveKit job ID identifies the agent job, not the trace. In the SDK upload path, the [recording receiver](../src/finchvox/collector/livekit_recording.py) saves the upload and waits for a unique call trace with that job ID, ignoring shutdown-only spans when matching. `202 Accepted` means it was saved, not that it is attached.

The Python auto-report endpoint [ranks matches](../src/finchvox/collector/livekit_reports.py) by job ID first, then room ID, then room name. For equally ranked matches it prefers the most recently modified trace file. With no match it returns `404` instead of queuing the report. Supplying a trace ID directly bypasses matching.

For example, if a trace is visible but its audio is missing, start in `collector/livekit_recording.py` for an SDK upload. Check whether audio was actually uploaded and whether the receiver found a unique trace for the job. A visible trace and an accepted upload do not, by themselves, mean they matched.

## Serve the replay

[The read API](../src/finchvox/ui_routes.py) loads the files. The [LiveKit adapter](../src/finchvox/adapters/livekit.py) translates LiveKit's span fields into a common set used by the conversation, metrics, and browser views. The API prefers the report's transcript when it has messages and otherwise builds it from the trace. Per-call metrics come from spans and reports, not stored raw OpenTelemetry metrics. [Pipecat has its own adapter](../src/finchvox/adapters/pipecat.py) and remains supported; new integration work targets LiveKit.

The browser loads the trace, transcript, and recording separately. Report-backed messages use their creation time (`created_at`); fallback messages get their timestamps from the trace. In both cases [transcript seeking](../ui/js/conversation.js) subtracts the earliest span's start time and only moves the audio when playback is paused. The recording can start later than the first span, and a report message's creation time can differ from when speech starts. A transcript click can therefore land early or late even when the correct recording is attached.

Finchvox has no built-in login and binds to the local machine by default. It does not collect SIP call attempts or media-server diagnostics. See [Data and privacy](../docs-site/src/content/docs/reference/data-and-privacy.md) before making it reachable from another machine.
