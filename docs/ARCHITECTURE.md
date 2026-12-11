# Finchvox architecture

This is a map of the current code for contributors. It follows one LiveKit call from the agent to replay. For setup, see [LiveKit capture and uploads](../docs-site/src/content/docs/reference/livekit-capture.md).

```text
Call:      Caller <--> LiveKit media server <--> LiveKit agent
Capture:   LiveKit agent --> Finchvox collector --> DuckDB + recording files
Replay:    Browser <-- Finchvox read API <-- DuckDB + recording files
Analysis:  CLI <-- API <-- analysis tables in the same DuckDB file
```

## Capture the call

Finchvox is not in the media path. It receives what the agent sends, not the audio packets going between the caller and LiveKit. [The server](../src/finchvox/server.py) runs the web app and both collector interfaces in one process.

The agent sends logs and traces. A trace groups timed steps, called spans, such as a model request. It does not contain playable audio. At the end of a call the agent can also send a `SessionReport`, with details such as conversation history and usage, and a finished recording. [Redirected SDK uploads](../src/finchvox/collector/observability_routes.py) send everything over HTTP.

The Python integration can send a local copy without replacing Cloud uploads. [`init_livekit()`](../src/finchvox/__init__.py#L293) sets up traces and optional logs over gRPC. During `on_session_end`, [`finalize_session()`](../src/finchvox/livekit.py#L135) flushes those exports, then sends the report and any available recording over HTTP.

## Match and store the evidence

The trace ID identifies the group of timed steps. [DuckDB capture](../src/finchvox/duckdb_capture.py) stores trace membership, spans, logs, reports, environment snapshots, recording references, and upload receipts in `<data-dir>/evidence.duckdb`. Recording bytes remain on disk. [The replay repository](../src/finchvox/duckdb_replay.py) keeps existing session links and reads the same committed evidence for the UI and ZIP exports.

The LiveKit job ID identifies the agent job, not the trace. The collector uses accepted spans to establish matching claims before committing links and evidence together. In the SDK upload path, the [recording receiver](../src/finchvox/collector/livekit_recording.py) saves the upload and waits for a unique call trace with that job ID, ignoring shutdown-only spans when matching. `202 Accepted` means it was saved, not that it is attached. A malformed report is rejected, and a bad saved upload does not stop attachment for other calls.

The Python auto-report endpoint requires a unique LiveKit job. With no reliable match it returns `404` instead of queuing the report. Supplying a trace ID directly bypasses job matching. A recording saved before the trace remains private; replay resolves audio through a published trace.

For example, if a trace is visible but its audio is missing, start in `collector/livekit_recording.py` for an SDK upload. Check whether audio was actually uploaded and whether the receiver found a unique trace for the job. A visible trace and an accepted upload do not, by themselves, mean they matched.

## Serve the replay

The generated [API reference](http://127.0.0.1:3000/openapi.json) describes the replay routes under `/api/sessions` and the timing-only search and evidence routes under `/api/v1`. Both use the same [span timing and service fields](../src/finchvox/trace_fields.py). The timing-only routes do not grant read-only permission on the rest of the local server.

[The read API](../src/finchvox/ui_routes.py) uses the session repository to read saved evidence. The [LiveKit adapter](../src/finchvox/adapters/livekit.py) translates LiveKit's span fields into a common set used by the conversation, metrics, and browser views. The API prefers the report's transcript when it has messages and otherwise builds it from the trace. Per-call metrics come from spans and reports, not stored raw OpenTelemetry metrics. [Pipecat has its own adapter](../src/finchvox/adapters/pipecat.py) and remains supported; new integration work targets LiveKit.

The browser loads the trace, transcript, and recording separately. The trace API uses the playback start stored with the finalized recording. When importing a ZIP without separate recording timing, Finchvox can read the start from the included LiveKit report. The browser uses the published start to place events on the waveform and falls back to the earliest trace step when it is missing. [Transcript seeking](../ui/js/conversation.js) prefers the report's speech start, then the message creation time; trace-derived messages use their trace timestamps. These seeks only move the audio while playback is paused. The report links a message to a trace step only when the same speaker and exact message text appear once in each source. The trace ruler remains relative to the first span.

The server owns the schedule for [Pipecat WAV chunk compression](../src/finchvox/audio_compressor.py). It scans Pipecat's dedicated audio directory at startup and once per minute while running. LiveKit uploads a finished recording and does not use this job.

Finchvox has no built-in login and binds to the local machine by default. It does not collect SIP call attempts or media-server diagnostics. See [Data and privacy](../docs-site/src/content/docs/reference/data-and-privacy.md) before making it reachable from another machine.

## Search saved evidence

[Local analysis](../docs-site/src/content/docs/reference/analysis.md) uses the same LiveKit adapter and reply measurements as replay. Finchvox builds the session, reply, and span rows with [the shared projection](../src/finchvox/analysis_records.py) and commits them in the same database transaction as the evidence. Queries see a consistent set of rows and counts. Analysis results become visible as soon as the corresponding evidence is published.

The [versioned API](../src/finchvox/analysis_routes.py) asks the [SQL reader](../src/finchvox/analysis_query.py) for the catalog, query results, and timing evidence. A query page and its count use the same revision. For an agent turn, the exact-span read uses that revision to find related steps through recorded parent IDs. The CLI calls that API. Each session row is one saved trace; a LiveKit job or call can produce multiple traces. Analysis responses leave out raw trace attributes, transcripts, recordings, and tool payloads.

## Import and export sessions

ZIP upload validates the archive in a temporary directory, then publishes it in DuckDB. ZIP export reads a saved trace and its artifacts. Startup opens the configured store directly; it does not import loose archives. See [data and privacy](../docs-site/src/content/docs/reference/data-and-privacy.md) for the data directory and backup layout.

## Adding a storage backend

The collector hands [OTLP requests](../src/finchvox/collector/otlp_records.py) to the selected capture implementation. The UI calls the [replay repository](../src/finchvox/session_repository.py) for saved evidence, and analysis routes take a [typed reader](../src/finchvox/analysis_types.py). A ClickHouse implementation can reuse those routes and the shared platform and measurement logic. It needs its own SQL and a way to keep call identity, telemetry, upload receipts, and deletions consistent when publishing across stores. DuckDB currently uses one transaction for those changes; a shared transaction interface would hide a real difference between the engines.
