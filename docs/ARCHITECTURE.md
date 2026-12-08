# Finchvox architecture

This is a map of the current code for contributors. It follows one LiveKit call from the agent to replay. For setup, see [LiveKit capture and uploads](../docs-site/src/content/docs/reference/livekit-capture.md).

```text
Call:      Caller <--> LiveKit media server <--> LiveKit agent
Capture:   LiveKit agent --> Finchvox collector --> session files
Replay:    Browser <-- Finchvox read API <-- session files
Analysis:  CLI <-- API <-- SQLite index <-- session files
```

## Capture the call

Finchvox is not in the media path. It receives what the agent sends, not the audio packets going between the caller and LiveKit. [The server](../src/finchvox/server.py) runs the web app and both collector interfaces in one process.

The agent sends logs and traces. A trace groups timed steps, called spans, such as a model request. It does not contain playable audio. At the end of a call the agent can also send a `SessionReport`, with details such as conversation history and usage, and a finished recording. [Redirected SDK uploads](../src/finchvox/collector/observability_routes.py) send everything over HTTP.

The Python integration can send a local copy without replacing Cloud uploads. [`init_livekit()`](../src/finchvox/__init__.py#L293) sets up traces and optional logs over gRPC. During `on_session_end`, [`finalize_session()`](../src/finchvox/livekit.py#L158) flushes those exports, then sends the report and any available recording over HTTP.

## Match and store the evidence

The trace ID identifies the group of timed steps and names the session folder, `<data-dir>/sessions/<trace-id>/`. Traces and logs are stored as JSONL (one JSON record per line). The report and recording are separate files, such as `livekit_report.json` and `audio.ogg`. The [replay session list](../src/finchvox/session_repository.py) reads saved sessions before slicing the requested page.

The LiveKit job ID identifies the agent job, not the trace. In the SDK upload path, the [recording receiver](../src/finchvox/collector/livekit_recording.py) saves the upload and waits for a unique call trace with that job ID, ignoring shutdown-only spans when matching. `202 Accepted` means it was saved, not that it is attached.

The Python auto-report endpoint [requires a unique job match](../src/finchvox/collector/livekit_reports.py) when a report includes a job ID. Reports arriving together share one archive scan on worker threads. Reports without a job ID can still fall back to room ID or room name. With no reliable match it returns `404` instead of queuing the report. Supplying a known trace ID directly bypasses matching.

For example, if a trace is visible but its audio is missing, start in `collector/livekit_recording.py` for an SDK upload. Check whether audio was actually uploaded and whether the receiver found a unique trace for the job. A visible trace and an accepted upload do not, by themselves, mean they matched.

## Serve the replay

The generated [API reference](http://127.0.0.1:3000/openapi.json) describes the replay routes under `/api/sessions` and the timing-only search and evidence routes under `/api/v1`. Both use the same [span timing and service fields](../src/finchvox/trace_fields.py). The timing-only routes do not grant read-only permission on the rest of the local server.

[The read API](../src/finchvox/ui_routes.py) loads the files. The [LiveKit adapter](../src/finchvox/adapters/livekit.py) translates LiveKit's span fields into a common set used by the conversation, metrics, and browser views. The API prefers the report's transcript when it has messages and otherwise builds it from the trace. Per-call metrics come from spans and reports, not stored raw OpenTelemetry metrics. [Pipecat has its own adapter](../src/finchvox/adapters/pipecat.py) and remains supported; new integration work targets LiveKit.

The browser loads the trace, transcript, and recording separately. The trace API uses the playback start saved for the finalized recording. It falls back to the LiveKit report for older recordings without separate timing metadata. The browser uses that start to place events on the waveform and falls back to the earliest trace step when it is missing. [Transcript seeking](../ui/js/conversation.js) prefers the report's speech start, then the message creation time; trace-derived messages use their trace timestamps. These seeks only move the audio while playback is paused. The report links a message to a trace step only when the same speaker and exact message text appear once in each source. The trace ruler remains relative to the first span.

The server owns the schedule for [legacy WAV chunk compression](../src/finchvox/audio_compressor.py). It scans at startup and once per minute while running. LiveKit uploads a finished recording and does not use this job.

Finchvox has no built-in login and binds to the local machine by default. It does not collect SIP call attempts or media-server diagnostics. See [Data and privacy](../docs-site/src/content/docs/reference/data-and-privacy.md) before making it reachable from another machine.

## Search saved evidence

[Local analysis](../docs-site/src/content/docs/reference/analysis.md) uses the same LiveKit adapter and reply measurements as replay. The [background indexer](../src/finchvox/analysis_index.py) copies the trace and report while holding the session's write lock. It parses the copy outside the lock and publishes the session, reply, and span rows together in SQLite. A malformed trace replaces that source's old rows with an unreadable status. Successful trace and report writes, imports, and deletions queue refreshes; the index uses the actual saved folder name as its key. Startup and periodic scans catch files changed outside those paths. Server shutdown waits for the index worker to exit. Saved files remain the source for replay and index recovery.

The [versioned API](../src/finchvox/analysis_routes.py) serves the catalog, queries, and timing evidence. A query page and its count use the same index revision. For an agent turn, the exact-span read uses that revision to find related steps through recorded parent IDs. The CLI calls that API. Each session row is one saved trace archive; a LiveKit job or call can produce multiple traces. Raw trace attributes, transcripts, recordings, and tool payloads are not in the index.
