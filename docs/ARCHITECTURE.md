# Finchvox architecture

This is a map of the current code for contributors. It follows one LiveKit call from the agent to replay. For setup, see [LiveKit capture and uploads](../docs-site/src/content/docs/reference/livekit-capture.md).

```text
Call:      Caller <--> LiveKit media server <--> voice agent
Capture:   voice agent --> /ingest (one listener) --> DuckDB + recording store
Replay:    Browser <-- Finchvox read API <-- DuckDB + recording store
Analysis:  CLI <-- API <-- analysis tables in the same DuckDB file
Assistant: MCP client <-- /mcp <-- the same analysis and replay readers
```

Recording bytes live in a recording store: local disk by default, or S3-compatible storage. The database keeps only their reference.

The CLI resolves startup settings once in [the typed configuration models](../src/finchvox/config.py) and passes them into the server. That configuration controls the one listener, recording storage and maintenance. A bind to a non-loopback address needs `access.origin`, and an HTTP origin must be loopback, so network access means HTTPS. The store binding and ownership marker are separate state checked at startup. Tests and embedded callers can construct `UnifiedServer` directly with low-level overrides such as a port of zero or an injected recording store. Those arguments apply to the server without changing `server.config`, which represents the supplied startup settings. Embedded callers own process shutdown; the CLI caps process shutdown at the configured grace period.

## Capture the call

Finchvox is not in the media path. It receives what the agent sends, not the audio packets going between the caller and LiveKit. [The server](../src/finchvox/server.py) runs the web app, the analysis API and every upload in one process on one HTTP(S) listener.

The agent sends logs and traces. A trace groups timed steps, called spans, such as a model request. It does not contain playable audio. At the end of a call the agent can also send a `SessionReport`, with details such as conversation history and usage, and a finished recording.

All of it arrives under `/ingest`, handled by [`ingest_routes.py`](../src/finchvox/collector/ingest_routes.py):

- `/ingest/otlp/v1/{traces,logs,metrics}`: standard OTLP/HTTP in protobuf, so any OpenTelemetry exporter works.
- `/ingest/v1/calls/{trace_id}/...`: what OTLP does not carry: environment data and the recording, whole (`recording`) or as numbered WAV parts (`recording/parts/{n}` then `recording/complete`).
- `/ingest/v1/livekit/session-report`: the Python integration's report and recording.
- `/ingest/livekit/<token>/observability/...`: the LiveKit SDK's own uploads. Their paths are LiveKit's, so they carry no Finchvox version.

The framework adapters exist on both sides. In the agent process, [`finchvox.livekit`](../src/finchvox/livekit.py) and [`finchvox.pipecat`](../src/finchvox/pipecat.py) hook into their framework's lifecycle, and the shared [`client.py`](../src/finchvox/client.py) decides the URL, the credential and the OTLP/HTTP exporters. In the server, the [adapters](../src/finchvox/adapters/) interpret each platform's spans.

## Permissions and deployments

One middleware, `SharedAccess` in [`shared_routes.py`](../src/finchvox/shared_routes.py), runs before routing and before any body is read. Its `_operation` function maps each method and path to a role: public, browser account, operator, timing credential, or upload credential. Analysis routes under `/api/v1/` take a timing or content key, or, when no key is sent, the browser sign-in; `/mcp` takes keys only. Every `/ingest` route needs an upload credential; an unlisted path is `404`. The middleware also checks the request's scheme and `Host` against the configured origin and requires a same-origin header on browser writes. Accounts are always on: there is no login-free mode. The first start prints a first-admin setup code.

An account can issue up to ten named assistant or script keys from its browser. The database keeps a digest of the secret, a separate ID for revocation and audit, and the last use. The server saves the first use immediately and later uses at most once a minute per key. CLI sign-in still issues its own device credential.

The deployment is the identity of the upload credential. Handlers never read it from the request, and storage keys for traces, jobs and receipts include it, so two deployments that send the same trace or job IDs stay separate calls. The LiveKit SDK cannot send a Finchvox header, so for its routes the middleware reads the credential from the path, then rewrites the path before routing and access logging. `RedactAccessLog` also removes malformed path credentials and one-time codes from uvicorn's log.

## Match and store the evidence

The trace ID identifies the group of timed steps. [DuckDB capture](../src/finchvox/duckdb_capture.py) stores trace membership, spans, logs, reports, environment snapshots, recording references, and upload receipts in `<data-dir>/finchvox.duckdb`. Recording bytes go through [the recording store](../src/finchvox/recording_store.py), which uses obstore against local disk or S3-compatible storage. Recording keys use a filesystem-safe encoding of the trace ID and a digest of the contents. [The replay repository](../src/finchvox/duckdb_replay.py) keeps existing session links and reads the same committed evidence for the UI and ZIP exports. [The delivery module](../src/finchvox/recording_response.py) serves audio ranges for both backends.

See [Recording storage in Developer Notes](DEVELOPER_NOTES.md#recording-storage) for backend decisions and verification.

The LiveKit job ID identifies the agent job, not the trace. The collector uses accepted spans to establish matching claims before committing links and evidence together. A saved trace without job evidence can later join a uniquely matched call without changing its replay address. Replay shows each call once: a trace linked to it only by job ID, such as the separate `job_shutdown` trace from LiveKit Agents 1.9, appears in the conversation trace's timeline and logs rather than as its own session, and its address opens that call. Both LiveKit report paths, the SDK's upload and the Python integration's `session-report`, go through the same pending queue in the [recording receiver](../src/finchvox/collector/livekit_recording.py). It saves the upload and waits for a unique conversation trace with that job ID in the same deployment. `202 Accepted` means it was saved, not that it is attached. A malformed report, or one with no job ID, is rejected, and a bad saved upload does not stop attachment for other calls. A recording saved before the trace remains private; replay resolves audio through a published trace.

Recordings sent through `/ingest/v1/calls/...` name their trace directly. Parts are stored as they arrive in [`audio_handler.py`](../src/finchvox/collector/audio_handler.py); `recording/complete` compresses them at once with ffmpeg, and otherwise the server's timer finishes idle parts.

For example, if a trace is visible but its audio is missing, start in `collector/livekit_recording.py` for a LiveKit upload. Check whether audio was actually uploaded and whether the receiver found a unique trace for the job. A visible trace and an accepted upload do not, by themselves, mean they matched.

## Serve the replay

The generated API reference (`/openapi.json`, served to signed-in browsers; Swagger and ReDoc are off because they load from a CDN) describes the replay routes under `/api/sessions` and the timing-only search and evidence routes under `/api/v1`. Both use the same [span timing and service fields](../src/finchvox/trace_fields.py). The timing-only routes do not grant read-only permission on the rest of the local server.

[The read API](../src/finchvox/ui_routes.py) uses the session repository to read saved evidence. The [LiveKit adapter](../src/finchvox/adapters/livekit.py) translates LiveKit's span fields into a common set used by the conversation, metrics, and browser views. The API prefers the report's transcript when it has messages and otherwise builds it from the trace. The report's history holds only replies that played, so the API adds LiveKit agent turns from the trace that were dropped before playing or cut off, each marked with its `turn_status`. It also adds caller turns LiveKit committed but left out of its history (`not_in_history`), but only when every caller message in the history is linked to its trace turn, so a history message stored under different text can't appear twice. The [conversation module](../src/finchvox/conversation.py) classifies agent turns once, from `lk.interrupted` and `lk.playout.position`; the transcript, the metrics turn counts, and reply-timing coverage all use that classification. Per-call metrics come from spans and reports, not stored raw OpenTelemetry metrics. [Pipecat has its own adapter](../src/finchvox/adapters/pipecat.py) and remains supported; new integration work targets LiveKit.

The browser loads the trace, transcript, and recording separately. The trace API uses the playback start stored with the finalized recording. When importing a ZIP without separate recording timing, Finchvox can read the start from the included LiveKit report. The browser uses the published start to place events on the waveform and falls back to the earliest trace step when it is missing. [Transcript seeking](../ui/js/conversation.js) prefers the report's speech start, then the message creation time; trace-derived messages use their trace timestamps. These seeks only move the audio while playback is paused. The report links a message to a trace step only when the same speaker and exact message text appear the same number of times in each source; repeats pair in time order. The trace ruler remains relative to the first span.

Two surfaces read a call. The routes under `/api/sessions/` serve the replay page and change with it. The routes under `/api/v1/sessions/{id}/` are the stable contract for integrations and assistants: the summary, the timing steps, and, with a content key or browser sign-in, the transcript, exchanges and audio. MCP returns the same records as those routes.

The transcript (`transcript_lines` in [conversation replay](../src/finchvox/conversation_replay.py)) also publishes speech offsets for LiveKit. It uses the report's speech times or linked speaking spans and subtracts the stored recording start. It reads only the recording header to identify stereo Ogg Opus and returns a command the client can run locally.

The content-only exchanges route uses [the same replay data](../src/finchvox/exchanges.py) to gather the evidence for one caller turn. It follows saved parent IDs to identify steps, then uses time order where LiveKit leaves out a link, such as between caller and agent turns. It labels guesses and reuses the same measured and estimated reply times as the metrics route.

The [call summary](../src/finchvox/call_summary.py) selects setup and timing fields for either reading credential. Only a content key or a browser sign-in can add instruction excerpts from the session report, and only a response with excerpts counts as a content read.

The server owns the schedule for [Pipecat WAV part compression](../src/finchvox/audio_compressor.py). It scans Pipecat's dedicated audio directory at startup and then on the configured interval (60 seconds by default), unless `recording/complete` already compressed the call. LiveKit uploads a finished recording and does not use this job.

Finchvox binds to `127.0.0.1` over plain HTTP by default, or serves HTTPS directly when TLS files are configured. Browser sessions, timing credentials and upload credentials are revocable and stored as token digests in a separate schema of `finchvox.duckdb`, so the same data directory keeps its accounts across HTTP and HTTPS restarts. That schema has its own version in `shared.schema_version`. Because the secrets behind its digests can't be issued again, a version that changes these tables adds an entry to `_MIGRATIONS` in [shared_accounts.py](../src/finchvox/shared_accounts.py), which runs in place in the startup transaction. Finchvox refuses accounts tables written by a newer version, or whose layout it doesn't recognise, and changes nothing. The cookie is `finchvox` over HTTP and `__Host-finchvox` over HTTPS. The operator's authorization is needed for archive mutations and team settings. Audit events go to capped files outside DuckDB. Finchvox does not collect SIP call attempts or media-server diagnostics.

The raw report and span identifiers stay in the evidence. ZIPs are explicitly published by the operator, and old data keeps its original replay links.

## Search saved evidence

[Local analysis](../docs-site/src/content/docs/reference/analysis.md) uses the same LiveKit adapter, reply measurements, reply counts, and estimates for untimed replies as replay. For each saved trace, Finchvox builds one trace row, one row per caller or agent turn, one row per span, and one row per `finchvox.measurement` span event the agent added with [the shared projection](../src/finchvox/analysis_records.py), and commits them in the same database transaction as the evidence. [The event rules](../src/finchvox/measurements.py) are shared with the agent-side `record_measurement()` helper; an event that breaks them is skipped and counted, not stored. Every row also carries the agent's labels: `finchvox.label.<key>` attributes from the span's resource, the call's agreeing spans, the span itself and, for a measurement, the event, merged narrowest-first under [one set of rules](../src/finchvox/labels.py). Turn rows carry the measured reply time and the estimate in separate columns, and each stage timing once. A report that arrives after the spans re-indexes the trace when it changes the turn rows. Analysis results become visible as soon as the corresponding evidence is published.

The analysis tables live in their own `analysis` schema of `finchvox.duckdb`. They are derived from the evidence, so they are rebuilt rather than migrated. Each column is declared once in [the analysis schema](../src/finchvox/analysis_schema.py), which generates the table definitions, the catalog fields, and the API row types. `analysis.index_state` stores the analysis version. At startup, if that version or the tables' layout differs from what the code creates, Finchvox drops the `analysis` schema and rebuilds every saved trace's rows in one write transaction. An interrupted rebuild leaves the previous tables, and the next start tries again. The evidence and the accounts schema are not touched.

Calls aren't stored: the `calls` dataset groups trace rows by `call_traces.call_id` when a question runs, so a late shutdown trace or a trace reclassified into its call counts under the right call without re-projecting anything. Every dataset windows on the call's start. The [versioned API](../src/finchvox/analysis_routes.py) asks the [SQL reader](../src/finchvox/analysis_query.py) for the catalog, questions, and timing evidence. A question returns rows, or with metrics, groups with totals and coverage; every field and function name comes from the catalog, every value is bound, and each question runs on its own reader cursor with a time limit, so a heavy one can't slow ingest. One answer reads one revision. For an agent turn, the exact-span read uses that revision to find related steps through recorded parent IDs. The CLI calls that API. Analysis responses leave out raw trace attributes, transcripts, recordings, and tool payloads.

## Connect assistants

[`/mcp`](../src/finchvox/mcp_server.py) uses the official MCP SDK on the same listener. Each request is authenticated by `SharedAccess`; the SDK does not keep a client session. The list of tools is filtered for the current key, and the content tools check access again when called. The tools directly reuse the analysis and replay readers, and they share the HTTP audit log. Every tool that reads saved calls, and the `/api/v1` question and step routes, take a slot from one [concurrency limit](../src/finchvox/query_capacity.py) per account and per server: tools run on the same worker threads that check upload keys, so this keeps uploads moving. Audio is read from the recording store and returned unchanged within the configured tool limits. Replay links in tool answers carry the server's origin.

## Import and export sessions

ZIP upload validates the archive in a temporary directory, then publishes it in DuckDB. ZIP export reads a saved trace and its artifacts. Startup checks the evidence tables' version and layout before binding to storage or running recovery, and refuses a database that doesn't match. The analysis tables are left out of that check and rebuilt instead. A 0.0.19 database is refused with a message to start 0.0.20 on it first, which restamps it. Development stores from before 0.0.19 move through explicit ZIP exports. See [data and privacy](../docs-site/src/content/docs/reference/data-and-privacy.md) for the data directory and backup layout.

## Adding a storage backend

The ingest routes hand [OTLP requests](../src/finchvox/collector/otlp_records.py) to the selected capture implementation. The UI calls the [replay repository](../src/finchvox/session_repository.py) for saved evidence, and analysis routes take a [typed reader](../src/finchvox/analysis_types.py). gRPC could return later as another transport into the same writers ([why it was removed](DEVELOPER_NOTES.md#upload-transport-why-grpc-was-removed)). A ClickHouse implementation can reuse those routes and the shared platform and measurement logic. It needs its own SQL and a way to keep call identity, telemetry, upload receipts, and deletions consistent when publishing across stores. DuckDB currently uses one transaction for those changes; a shared transaction interface would hide a real difference between the engines.
