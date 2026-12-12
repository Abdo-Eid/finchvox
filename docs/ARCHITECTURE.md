# Finchvox architecture

This is a map of the current code for contributors. It follows one LiveKit call from the agent to replay. For setup, see [LiveKit capture and uploads](../docs-site/src/content/docs/reference/livekit-capture.md).

```text
Call:      Caller <--> LiveKit media server <--> LiveKit agent
Capture:   LiveKit agent --> Finchvox collector --> DuckDB + recording store
Replay:    Browser <-- Finchvox read API <-- DuckDB + recording store
Analysis:  CLI <-- API <-- analysis tables in the same DuckDB file
```

Recording bytes live in a recording store: local disk by default, or S3-compatible storage. The database keeps only their reference.

The CLI resolves startup settings once in [the typed configuration models](../src/finchvox/config.py) and passes them into the server. That configuration controls listeners, gRPC worker count, recording storage and maintenance. The store binding and ownership marker are separate state checked at startup. Tests and embedded callers can construct `UnifiedServer` directly with low-level overrides such as a port of zero or an injected recording store. Those arguments apply to the server without changing `server.config`, which represents the supplied startup settings. Embedded callers own process shutdown; the CLI caps process shutdown at the configured grace period.

## Capture the call

Finchvox is not in the media path. It receives what the agent sends, not the audio packets going between the caller and LiveKit. [The server](../src/finchvox/server.py) runs the web app and both collector interfaces in one process.

The agent sends logs and traces. A trace groups timed steps, called spans, such as a model request. It does not contain playable audio. At the end of a call the agent can also send a `SessionReport`, with details such as conversation history and usage, and a finished recording. [Redirected SDK uploads](../src/finchvox/collector/observability_routes.py) send everything over HTTP.

The Python integration can send a local copy without replacing Cloud uploads. [`init_livekit()`](../src/finchvox/__init__.py#L293) sets up traces and optional logs over gRPC. During `on_session_end`, [`finalize_session()`](../src/finchvox/livekit.py#L135) flushes those exports, then sends the report and any available recording over HTTP.

## Match and store the evidence

The trace ID identifies the group of timed steps. [DuckDB capture](../src/finchvox/duckdb_capture.py) stores trace membership, spans, logs, reports, environment snapshots, recording references, and upload receipts in `<data-dir>/evidence.duckdb`. Recording bytes go through [the recording store](../src/finchvox/recording_store.py), which uses obstore against local disk or S3-compatible storage. Recording keys use a filesystem-safe encoding of the trace ID and a digest of the contents. [The replay repository](../src/finchvox/duckdb_replay.py) keeps existing session links and reads the same committed evidence for the UI and ZIP exports. [The delivery module](../src/finchvox/recording_response.py) serves audio ranges for both backends.

See [Recording storage in Developer Notes](DEVELOPER_NOTES.md#recording-storage) for backend decisions and verification.

The LiveKit job ID identifies the agent job, not the trace. The collector uses accepted spans to establish matching claims before committing links and evidence together. A saved trace without job evidence can later join a uniquely matched call without changing its replay address. In the SDK upload path, the [recording receiver](../src/finchvox/collector/livekit_recording.py) saves the upload and waits for a unique conversation trace with that job ID. `202 Accepted` means it was saved, not that it is attached. A malformed report is rejected, and a bad saved upload does not stop attachment for other calls.

The Python auto-report endpoint requires a unique LiveKit job. With no reliable match it returns `404` instead of queuing the report. Supplying a trace ID directly bypasses job matching. A recording saved before the trace remains private; replay resolves audio through a published trace.

For example, if a trace is visible but its audio is missing, start in `collector/livekit_recording.py` for an SDK upload. Check whether audio was actually uploaded and whether the receiver found a unique trace for the job. A visible trace and an accepted upload do not, by themselves, mean they matched.

## Serve the replay

The generated [API reference](http://127.0.0.1:3000/openapi.json) describes the replay routes under `/api/sessions` and the timing-only search and evidence routes under `/api/v1`. Both use the same [span timing and service fields](../src/finchvox/trace_fields.py). The timing-only routes do not grant read-only permission on the rest of the local server.

[The read API](../src/finchvox/ui_routes.py) uses the session repository to read saved evidence. The [LiveKit adapter](../src/finchvox/adapters/livekit.py) translates LiveKit's span fields into a common set used by the conversation, metrics, and browser views. The API prefers the report's transcript when it has messages and otherwise builds it from the trace. Per-call metrics come from spans and reports, not stored raw OpenTelemetry metrics. [Pipecat has its own adapter](../src/finchvox/adapters/pipecat.py) and remains supported; new integration work targets LiveKit.

The browser loads the trace, transcript, and recording separately. The trace API uses the playback start stored with the finalized recording. When importing a ZIP without separate recording timing, Finchvox can read the start from the included LiveKit report. The browser uses the published start to place events on the waveform and falls back to the earliest trace step when it is missing. [Transcript seeking](../ui/js/conversation.js) prefers the report's speech start, then the message creation time; trace-derived messages use their trace timestamps. These seeks only move the audio while playback is paused. The report links a message to a trace step only when the same speaker and exact message text appear once in each source. The trace ruler remains relative to the first span.

The server owns the schedule for [Pipecat WAV chunk compression](../src/finchvox/audio_compressor.py). It scans Pipecat's dedicated audio directory at startup and then on the configured interval (60 seconds by default). LiveKit uploads a finished recording and does not use this job.

Finchvox has no built-in login and binds to the local machine by default. It does not collect SIP call attempts or media-server diagnostics. See [Data and privacy](../docs-site/src/content/docs/reference/data-and-privacy.md) before making it reachable from another machine.

## Search saved evidence

[Local analysis](../docs-site/src/content/docs/reference/analysis.md) uses the same LiveKit adapter and reply measurements as replay. Finchvox builds the session, reply, and span rows with [the shared projection](../src/finchvox/analysis_records.py) and commits them in the same database transaction as the evidence. Queries see a consistent set of rows and counts. Analysis results become visible as soon as the corresponding evidence is published.

The [versioned API](../src/finchvox/analysis_routes.py) asks the [SQL reader](../src/finchvox/analysis_query.py) for the catalog, query results, and timing evidence. A query page and its count use the same revision. For an agent turn, the exact-span read uses that revision to find related steps through recorded parent IDs. The CLI calls that API. Each session row is one saved trace; a LiveKit job or call can produce multiple traces. Analysis responses leave out raw trace attributes, transcripts, recordings, and tool payloads.

## Import and export sessions

ZIP upload validates the archive in a temporary directory, then publishes it in DuckDB. ZIP export reads a saved trace and its artifacts. Startup checks the database version and table layout before binding to storage or running recovery. Earlier development stores move through explicit ZIP exports. See [data and privacy](../docs-site/src/content/docs/reference/data-and-privacy.md) for the data directory and backup layout.

## Adding a storage backend

The collector hands [OTLP requests](../src/finchvox/collector/otlp_records.py) to the selected capture implementation. The UI calls the [replay repository](../src/finchvox/session_repository.py) for saved evidence, and analysis routes take a [typed reader](../src/finchvox/analysis_types.py). A ClickHouse implementation can reuse those routes and the shared platform and measurement logic. It needs its own SQL and a way to keep call identity, telemetry, upload receipts, and deletions consistent when publishing across stores. DuckDB currently uses one transaction for those changes; a shared transaction interface would hide a real difference between the engines.
