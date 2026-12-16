# Developer Notes

Engineering findings worth keeping across changes. Use the [docs site](../docs-site/) for user guidance and [Architecture](ARCHITECTURE.md) for how Finchvox works today. Each test result applies to the setup and versions recorded for that run.

## Accounts and onboarding

Finchvox owns its accounts, so a team can run it without a company sign-in service or an authenticating proxy. The same account model and permission checks apply on a laptop and on a team server. Only the transport differs: loopback HTTP, or HTTPS for network access. A setup a developer rehearses alone is then the one the team uses. An earlier build kept loopback login-free and turned accounts on only with HTTPS. That made adding a password on the same laptop also require a certificate and a different upload setup, so it was dropped.

The model is deliberately small: one instance is one team's workspace, every signed-in teammate sees every saved call, and permissions differ by action rather than by role. Browser replay, timing reads, uploads for each deployment, and operator maintenance use separate credentials. The [permission table](../docs-site/src/content/docs/reference/settings.md#accounts-and-https-access) lists the routes.

Onboarding follows self-hosted tools that work without outbound email:

- [Coolify](https://coolify.io/docs/start-with-self-hosted#2-access-the-dashboard) documents the risk of the first visitor claiming a fresh instance. Finchvox prints a one-time setup code on the server instead, and setup does not reopen once an admin exists. On a server that code can land in logs others read (`docker logs`, a log collector), so, as Coolify's `ROOT_USER_EMAIL` and `ROOT_USER_PASSWORD` do, `access.first_admin` creates the admin from configuration with no code at all. Its password can come from a file, following PostgreSQL's `POSTGRES_PASSWORD_FILE`, so a committed YAML or a container's environment needn't hold it. The settings are read only while no account exists, so they can't later reset a password. The sign-in limit counts attempts per account rather than for the whole server, so one client can't lock everyone out, and counts each attempt on arrival, so simultaneous ones can't all pass. Password checks run on two threads of their own (an anyio `CapacityLimiter`), so waiting sign-ins are suspended coroutines rather than held threads from the pool that uploads and replay share. In a local run with 100 simultaneous wrong sign-ins, a signed-in `GET /api/sessions` peaked at 2.9 s when sign-in waited in the shared pool and at 0.12 s with its own threads (about 13 ms when idle); of 30 simultaneous wrong passwords for one account, 10 were checked and 20 refused.
- Invites are copyable links, as in [Coolify's team members](https://coolify.io/docs/core/team/members/add-a-member). Pending invitations and active teammates are listed together, as in [Dokploy's user settings](https://docs.dokploy.com/docs/core/interface-overview#users).
- Recovery is operator-assisted: a short-lived single-use reset link that revokes the account's sessions. A locked-out first admin is recovered with `finchvox accounts recover-admin` on the server. [Dokploy also recovers its admin](https://docs.dokploy.com/docs/core/reset-password) from the server.

For comparison, [LiveKit Cloud Agent Insights](https://docs.livekit.io/testing/observability/insights/#permissions) grants access through project admins, and [Langfuse](https://langfuse.com/docs/administration/rbac) groups access by organization and project. They show collection-level access; they are not evidence that the first team needs finer controls. Password hashing uses [`pwdlib` with Argon2](https://fastapi.tiangolo.com/tutorial/security/oauth2-jwt/#install-pwdlib), which FastAPI recommends. [Better Auth](https://www.better-auth.com/docs/concepts/session-management) was considered and not chosen: it would manage more of the session lifecycle, but adds a JavaScript service and a separate auth datastore to a one-process Python server.

### Starting twice

Two things only one Finchvox can hold are the data folder (DuckDB locks `evidence.duckdb`) and the listener port. `finchvox start` checks them in that order after configuration and storage, and before printing the banner, so a server that can't listen never prints a setup code. The messages follow the Next.js dev server: say what is taken, by which process and at what address, and how to fix it, without a traceback. The holding process ID comes from DuckDB's lock error. The running server also writes `running.json` (process ID and origin) in its data folder, so a second start on another port can still name the first one's address. That file is read only after the lock error, so one left by a crash is never trusted alone.

Unlike the Next.js dev server, Finchvox does not move to the next free port by itself. Agents send calls to an upload address that includes the port, and browser sign-in is tied to the origin, so a silent move would leave agents sending to nothing. The message suggests `--port` instead. In-process tests run `start` with a stand-in server, so `tests/conftest.py` treats ports as free; the port check has its own test with a real socket.

## Deferred features

These are possible later additions beyond one team on one instance.

### Roles

The operator and ordinary teammate have fixed permissions. Add configurable roles when teammates need different actions on the same data, such as allowing replay while reserving ZIP downloads for a smaller group.

### Workspaces and membership

One Finchvox instance serves as the team's workspace in the first multi-user deployment. An operator invites teammates or provisions their individual accounts. There is no public signup or separate organization to create. Signed-in teammates can see every call saved for replay on that instance, whether it came from a live upload or a ZIP import.

Revisit separate workspaces when more than one team needs to use the same installation without sharing call data, whether Finchvox is hosted or self-hosted. An account identifies a person; workspace membership determines whose calls they can see. For example, Maya can have an account and still see no Acme calls until she accepts an invitation from an Acme admin. If that need arises, compare workspace isolation inside one instance with separate instances. Public signup is a separate choice: creating an account would not grant membership in an existing workspace.

### Time-based retention

Deletion is manual today: no timer removes old calls. A retention rule, such as a fixed period for audio or traces, can be added later once an owner decides the period and its scope. Test any such rule against saved evidence, analysis rows, downloads, and backups together, not just the live archive.

### Automatic backups

Finchvox uses a [manual full-backup procedure](../docs-site/src/content/docs/reference/data-and-privacy.md#back-up-the-data-directory) today. It copies the database and its associated recordings together. The existing [session ZIP export](../docs-site/src/content/docs/reference/data-and-privacy.md#move-or-remove-a-session) downloads one call for transfer or replay.

For future backup automation, **Back up now** and a scheduled run should trigger the same full-backup operation. It must create a consistent copy, report failures, and produce a backup an operator can restore. The destination is a storage choice, such as a filesystem or S3-compatible bucket; backup does not require another database. If a deployment needs later deletions to survive an older restore, decide how to recover those records independently of the older copy.

### Session ZIP export from a running server

The offline export is built: `finchvox sessions export` (see [Move or remove a session](../docs-site/src/content/docs/reference/data-and-privacy.md#move-or-remove-a-session)) reads the stopped data directory and needs no permission beyond reading it. Downloading from a running server by script still needs a credential scope that may read full call content, issued only to a signed-in person and audited as `zip_download` like the browser. A timing credential must keep its current limits.

### Audio clips for audio-capable models

A model that listens to audio is most useful checking one moment against the transcript: what the caller said at 01:56 against the final speech-to-text for that turn. Finchvox serves only the whole stereo recording (`GET /api/sessions/{id}/audio`). Byte ranges exist, but in compressed audio such as Ogg a byte range doesn't select a time, so there is no way to ask for 01:56–02:01. Transcript turns are not joined to their window in recording time either. For the 15 December phone-number review, the clips and a transcript timed from the recording start were cut by hand. The deferred MCP design in the project plan noted the same gap ("bounded audio excerpts").

Three additions, in order:

1. **A clip route:** `GET /api/sessions/{id}/audio/clip?start=116.0&end=121.0&channel=caller|agent|both` returns a short WAV. The server decodes and cuts, so it works for every stored format; cap the length.
2. **Recording times on transcript turns:** `audio_start` and `audio_end` in seconds from the recording start on each `/conversation` turn, so turn → clip is one step.
3. **"Export for listening":** a session-page download with one caller clip per user turn and a transcript that points to each clip, for tools that only take uploaded files. Hosted chat apps can't reach `127.0.0.1`.

Both routes follow the full recording's rule: a signed-in browser session, not a timing token. Letting scripts or assistants fetch audio is a separate permission decision.

### Standalone analysis CLI

Keep the CLI in the Finchvox package for the first shared deployment. Revisit a separate client install when someone needs to query a shared server without installing the server package. Browser-based CLI sign-in can work with the bundled client; it does not depend on splitting the package.

## Analyst access and evidence

**Measure discovery and evidence together.** Give each fresh analyst only a loopback connection, a time window, and one question with a known synthetic answer. Exclude shell, file, full-trace, payload, and write access from the trial. Record calls including discovery, denials, repeats, response bytes, elapsed time, and any custom parsing. Have someone open the cited span separately in the browser. Include an unmeasured session, a true zero, and a failed tool step followed by a retry.

A pre-analysis baseline (`ddb6850`) found one slow session out of two measured, with one missing. It took seven reads, including one denied full-trace request. A later unpublished prototype used catalog examples to show when a single page was enough. It answered slow replies, failed tools, and service comparisons in three, two, and two tool calls respectively, including discovery. Its slow reply was 3,520 ms with 3,200 ms to first model output. Chrome opened the cited spans, including successive links in the same tab. The prototype's assistant adapter was removed. The supported interfaces are the [local HTTP API and CLI](../docs-site/src/content/docs/reference/analysis.md).

**A smaller response does not restrict server access.** The local HTTP listener serves replay, analysis, archive management, and uploads. `POST /api/v1/query` reads saved evidence; a replay citation opens a separate browser route. The server's data directory is shown only to operators (`GET /api/settings/server`), not in the `/api/sessions` list. Historically the gRPC listener was unencrypted and redirected uploads were unauthenticated; both are gone ([why](#upload-transport-why-grpc-was-removed)), and every route now needs an account or credential. Treat text from transcripts, logs, and tool results as evidence, not instructions for the analyst.

**Timing and attribution are different.** The selected-turn read follows recorded parent IDs, not overlapping timestamps. It reports up to 50 model, speech, and tool steps plus the full count. Timings are SDK measurements, not measurements of audible latency. Report-only tool events have generated IDs and aren't timed trace steps. Transcript-to-trace links are useful for navigation, but even a unique speaker/text match is different from a recorded parent relationship.

**Test archive replacement against an already-populated index.** An import can succeed even when some fields cannot be projected into analysis. For example, importing a ZIP with a `null` span name used to leave the saved trace in place and take all analysis reads offline. The regression replaces an indexed archive with that input, checks that a healthy archive still answers queries, and restores the damaged archive without restarting. A separate case test uses the actual filesystem: two spellings can refer to one saved folder on Windows and to two different folders on Linux.

### Questions chosen when asked

The analysis API used to grow one summary column per question (`max_reply_latency_ms`, `estimated_reply_count`, and so on). Each new question meant a schema change and, before analysis tables were rebuilt automatically, a re-import; the columns also fixed the counting unit (one row per trace, so 8 "sessions" for 4 calls) and needed paragraphs of documentation to tell apart. They were replaced (December 2026, pre-release, so as a breaking change) by detailed rows (`calls`, `turns`, `spans`) and one question format: a list of metrics chosen in the request, grouping, totals, and coverage. The design follows two existing tools rather than inventing one. [Mastra's custom metrics](https://mastra.ai/blog/introducing-custom-metrics) declare nothing in advance (`emit(name, value, labels)`, with `count`, `count_distinct`, `sum`, `avg` and percentiles chosen at query time) and drop high-cardinality labels by default. Langfuse's metrics API uses one query object with several metrics per request and allows grouping by per-row IDs only in ranked queries; that summary came from a digest of their docs, so the pattern was copied, not their field names.

Choices worth keeping, each tested in [`test_analysis_questions.py`](../tests/test_analysis_questions.py):

- **Percentiles use `quantile_disc`**, which returns an actual value (94 where `quantile_cont` gave 94.05 on 100 test values), so a percentile is a reply someone can open.
- **`share` divides by the rows that have a value.** Dividing by all rows would count every untimed reply as "under 3 s". A null test (`not_null`) divides by every row, which is how "how many heard replies were timed" is asked.
- **`slowest` uses an ordered list with a tie-break,** not `arg_max(…, n)`, whose order for ties isn't fixed, so a re-run returns the same links.
- **Metric results use positional SQL aliases;** a caller's metric name never reaches the SQL. Field and function names come only from the catalog.
- **The risk is load, not injection.** Each question sets `SET SESSION max_execution_time` on its own reader cursor. In DuckDB 2.0.1 the setting is listed as `GLOBAL`, but set this way it stopped a long query after 0.24 s, also inside the reader's transaction, while the writer's connection stayed unlimited; `interrupt()` from a timer was the tested fallback. Global `memory_limit` and `threads` caps were not used, because they would also slow uploads and the analysis rebuild, and turning off DuckDB file access (`enable_external_access`) was not used, because it is database-wide, can't be turned back on, and guards against a threat a fixed list of fields doesn't have.
- **Left out on purpose:** approximate functions (a re-run must give the same number, and the data is small), correlation and regression (misleading with a few dozen calls), raw SQL (DuckDB's security guide advises against running untrusted SQL), and full-text search over transcripts (its extension isn't bundled, so an offline Docker install would try to download it; it would index call content and need purging on delete; it belongs to the MCP transcript-search decision). Time buckets and histograms wait for dashboards; DuckDB keys a histogram's overflow bucket by the largest integer, so it needs renaming before display.

The whole format is checked end to end in [`test_analysis_proof.py`](../tests/test_analysis_proof.py): six invented calls on two releases (seven traces, one a separate shutdown trace) with measured, estimated and untimed replies, a cut-off reply, a dropped draft, two models and a failed-then-retried tool. They are asked over HTTP with a content key and through the CLI, and every `slowest` link is followed to its turn.

### Agent measurements are span events

Some questions need a fact only the agent knows, such as an order the till accepted. The agent records it as a `finchvox.measurement` span event inside a tool or `on_session_end` (both run in spans LiveKit records), and the `measurements` dataset holds one row per event. Three other ways were rejected:

- **The OpenTelemetry metrics signal** arrives already summed, so the order ID and the step it happened in are gone, and a retry can't be counted once.
- **A new upload route** would need its own credential and ordering with the trace. A span event rides the trace upload that is already authenticated.
- **A span of our own** for events outside a step would add a session row; tools and `on_session_end` already run in recording spans, so the helper warns and drops a measurement with no span instead.

The default `LIVEKIT_OBSERVABILITY_URL` path needs no Finchvox package. [`test_livekit_observability_url.py`](../tests/test_livekit_observability_url.py) adds the event with the OpenTelemetry API in a process running LiveKit 1.9.1's own uploader and finds it through the analysis API. LiveKit's privacy filter with `allow_pii=False` removes `lk.pii.*` attributes and keeps the event, because none of its attributes is marked private ([`test_measurements.py`](../tests/test_measurements.py)). Protobuf JSON writes 64-bit integers as text, so a value is decoded by its OTLP type: `"1"` is a number only from `int_value`, and integers are parsed exactly, never through a float, which would merge two order IDs past 2^53 into one `business_id`. The business ID only works in `count_distinct`: no filter, comparison, `share` or grouping can use it, so a question can't test whether one ID exists. The design follows Mastra's `emit(name, value, labels)` with no definitions, adapted to traces.

### Two concepts: measurements and labels

While measurements were being built, several close ideas came up: a release named in code (`init(service_version=...)`), `agent.version` or `prompt.version` in LiveKit's span `metadata`, operator-chosen resource attributes, and measurement labels. They were folded into two concepts (December 2026, pre-release, so the unreleased `service_version` parameter was removed):

- **Measurements** are things that happened, counted.
- **Labels** are names to group by. They have one prefix (`finchvox.label.<key>`), one query form (`labels.<key>`) and one set of rules ([`labels.py`](../src/finchvox/labels.py)). A label can be set for the deployment (resource), the program (`metadata`, stamped on every span), one call (an attribute on any step) or one event. The narrowest wins, and a key that two steps of a call disagree on labels only those steps, so a conflict reads as no value rather than a wrong one.

Why this shape:
- **The release stays `service.version` on the resource**, OpenTelemetry's standard, because a build can stamp it from the commit through `OTEL_RESOURCE_ATTRIBUTES`. A Dockerfile can set environment variables but not span metadata.
- **Only the prefix opts a value in.** Reading `agent.version` or `prompt.version` because one snippet used it would mean one special case per key, and reading arbitrary attributes could expose values the agent never meant to share.
- **Participant attributes** (`local_participant.set_attributes`) are room state for clients and never reach the traces.
- **Label values aren't inspected.** A first version dropped values that looked personal: a UUID, an `@`, or six or more digits in a row. It was removed the same day. A pattern check isn't a masking model: it misses names, addresses and numbers spoken as words. It also gave false confidence, and it silently dropped real values, such as a date-style `prompt_version` of `20261216` or a short commit hash that happens to be all digits (about 4% of 7-character hashes). Finchvox consumes what the agent sends. The privacy control for content is LiveKit's `lk.pii` marking with `allow_pii=False`, which analysis already respects by never copying `lk.pii.*` attributes. The structural guarantee is that per-record IDs go in a measurement's `business_id`, which is only ever counted. Labels keep only shape rules: key pattern, at most eight per place, and values up to 64 characters.

[`test_labels.py`](../tests/test_labels.py) covers every scope reaching every dataset, conflicts, per-group coverage and the rules. `test_livekit_observability_url.py` sends a `metadata` label next to a build-stamped release through LiveKit 1.9.1's own uploader. LiveKit's `set_tracer_provider` must be called before the job starts (at the top of `agent.py`) with a provider that has a resource. A bare `TracerProvider()` replaces LiveKit's service name with `unknown_service`, and swapping providers inside the entrypoint left an "Exporter already shutdown" warning.

### Choosing a client interface

CLI packaging and Model Context Protocol (MCP) solve different setup problems. A thin CLI can spare a script or shell-capable assistant from installing server dependencies, while keeping query files and machine-readable results easy to rerun. A compatible MCP client can discover tools and their inputs without a Finchvox command or a custom connector on the user's machine. Both need a running server, a route to it, and appropriate credentials. The LiveKit voice agent still uploads through `/ingest`.

Compare both paths on a concrete task: “Which calls had replies slower than three seconds after 8 p.m.?” Query timings, inspect the exact supporting step, and have someone open its citation in the browser. Record setup steps as well as the discovery and evidence measures above. The versioned `/api/v1` API is the client contract for analysis. A future adapter should reuse its query and access checks; browser replay and LiveKit uploads can keep their own routes. Test discovery and timing reads before adding resources, prompts, or inline playback. Where the assistant makes requests matters: a hosted client may need a different network route and may receive call evidence outside the deployment.

## API reference and response behavior

The [generated OpenAPI reference](http://127.0.0.1:3000/openapi.json) lists the running app's routes. An earlier audit found incomplete field schemas on several JSON reads, JSON advertised for audio, ZIP and OTLP protobuf responses, and missing ingest request-body or success-status declarations. The schema is served to signed-in browsers at `/openapi.json`; Swagger and ReDoc are off because they load from a CDN. The app currently declares API version `0.1.0`, while the package is `0.0.19`; don't use the API version to identify the installed release without verifying what it represents.

When an operation becomes a supported client contract, compare its generated description with an actual request and response. The versioned catalog, query, and span routes declare response types in FastAPI. Grouping reads, ingestion, and archive management in the reference can improve discovery without changing access.

Other behavior to account for when a client needs it: log reads return the earliest `limit` entries without a date window or cursor; `/audio/status` can return `200` with no audio for a missing session while `/trace` returns `404`.

## Upload acknowledgments

- Redirected recording `202 Accepted` means Finchvox saved the upload for later matching. It does not confirm attachment or return a receipt. Once a trace identifies the job, the replay can show a pending upload or a known attachment problem; an unavailable recording alone does not tell you what the agent sent.
- Python `POST /ingest/livekit/session-report` returns `202 Accepted` into the same pending queue as the SDK's upload, matched by LiveKit job ID once traces arrive. It takes no trace ID and has no `404` for an unmatched job (an earlier API returned `201` or `404`).
- OpenTelemetry HTTP `200 OK` can still report rejected records. Check the response's partial-success information before treating the whole batch as stored.

### HTTPS verification

**Historical.** These runs used the upload relay described in the next section, which the path credential made unnecessary; the checks themselves still show what to repeat. On Windows, the [SDK check](DEVELOPMENT.md#check-account-and-upload-access) passed with LiveKit Agents **1.8.13**, **1.9.1**, and **1.9.2**, Caddy **2.11.9** in Docker, and a test CA trusted explicitly by the clients. It exercised all four requests: traces, logs, metrics, and report/recording. The saved evidence included the original synthetic Opus bytes, transcript, logs, and trace. A direct anonymous audio read was rejected. Repeat on SDK or relay upgrades because redirection is not a published third-party protocol.

A separate scripted room job used the **1.9.2** environment and a local LiveKit Server **1.13.11** in Docker. It supplied synthetic audio without calling an external model. Finchvox replayed a decodable recording, transcript, trace, and log marker. When the relay could not reach Finchvox, the job ended and the relay reported the failure. After the relay recovered, the next job produced a complete replay. The exercise did not prove recovery of evidence from the missed call.

Chrome opened and played a synthetic ZIP replay over HTTPS and displayed it at widths of 390, 768, and 1,440 pixels. The browser returned the CLI sign-in code to loopback, the bundled CLI used Windows Credential Manager, and CLI logout left the browser signed in. The browser used a temporary exception for the test certificate; the separate SDK check validated the test CA without an exception. A production voice model deployment and a separate staff workstation still need rollout verification.

A manual local restore rehearsal made a full copy, deleted a synthetic call from the newer store, and applied the current deletion records to the older copy while both stores were offline. The deleted call stayed out of the restored trace, recording, and analysis reads; the other recording was served. Resetting restored access invalidated the old password, and a fresh operator recovery code allowed sign-in.

### SDK redirection compatibility

In LiveKit Agents for Python 1.9.1, `LIVEKIT_OBSERVABILITY_URL` changes the destination for the SDK's existing LiveKit uploaders. Traces and logs use the SDK's OpenTelemetry HTTP exporters. The session report and audio use a separate HTTP request that builds its own authorization header. Both paths send a LiveKit observability token, which Finchvox ignores. The SDK cannot send a Finchvox header, but it keeps the path of the base URL and appends `/observability/...`. So Finchvox takes the credential from the path (`LIVEKIT_OBSERVABILITY_URL=<origin>/ingest/livekit/<token>`): the [access middleware](../src/finchvox/shared_routes.py) removes it from the scope before routing and access logging, and the routes are in [`ingest_routes.py`](../src/finchvox/collector/ingest_routes.py). An earlier design put a relay (Caddy) in front of each worker to replace the SDK's authorization header; the path credential made that obsolete, so the relay mentions in the verification notes above are historical.

LiveKit documents [custom trace exporters](https://docs.livekit.io/testing/observability/tracing/#other-backends) and [session report hooks](https://docs.livekit.io/testing/observability/data/#session-reports). Configuring an OpenTelemetry exporter to authenticate traces does not configure the SDK's recording request.

The [SDK compatibility test](../tests/test_livekit_observability_url.py) exercises the real SDK uploaders on loopback. It establishes that the current payloads produce a complete replay, not that uploads are authenticated. The redirect setting and upload formats are not documented as a third-party ingestion contract. Recheck traces, logs, transcript, and playable audio on the deployed SDK before upgrading it.

## Upload transport: why gRPC was removed

Finchvox used to accept traces and logs on a second listener, OTLP over gRPC on port 4317, beside the HTTP listener. (OTLP is OpenTelemetry's format for sending traces, logs and metrics; gRPC and HTTP are two ways of carrying it.) In December 2026, while making accounts and permissions apply everywhere, we removed gRPC and moved every upload under `/ingest` on the one HTTP(S) listener.

**What gRPC is good at, and why it did not help here.** gRPC runs over HTTP/2 and keeps one connection open for many small calls, which lowers per-request overhead and supports streaming. That matters for collectors receiving millions of spans a minute. It did not matter for Finchvox:

- OTLP/HTTP carries the same binary protobuf message as OTLP/gRPC, so the payload size is nearly identical.
- An OTLP export is one request and one response on either transport; Finchvox never used gRPC streaming.
- A voice call produces a few thousand spans and log lines, exported in batches every few seconds.
- The [OTLP exporter specification](https://opentelemetry.io/docs/specs/otel/protocol/exporter/) recommends `http/protobuf` as the default transport, and LiveKit's own uploader already used HTTP.

**What it cost.** A second port to open, publish in Docker and document. Its own TLS setup: the listener used `add_insecure_port`, so with HTTPS configured for the UI the upload credential and call content still crossed the network in plain text on 4317. Its own credential check: a gRPC interceptor had to repeat the HTTP middleware's rules and could drift from them (it only handled unary calls). And some reverse proxies and tunnels handle gRPC poorly, which made "put Finchvox behind Caddy or a VPN" harder.

**What replaced it.** The Python clients use the OpenTelemetry HTTP exporters (`finchvox.client.Connection.span_exporter` and `log_handler`) and send to `/ingest/otlp/v1/{traces,logs}`. Every upload now passes the same [`SharedAccess` permission check](../src/finchvox/shared_routes.py) and the same TLS settings, and the deployment always comes from the upload credential. See [ingest routes](../src/finchvox/collector/ingest_routes.py) for the full surface.

**If it is ever needed again.** A transport should only deliver data to the existing internal writers (`DuckDBCapture.export_traces` and `export_logs`). gRPC could come back as one more way into `/ingest`, reusing the listener's certificate and the same credential check, if a client can only send gRPC or measured upload volume makes per-request overhead matter. Earlier measurements in this file that mention gRPC (shutdown timing, mixed load) describe the transport at that time and are kept as a baseline.

## LiveKit shutdown

Measure from hang-up until the SDK finishes closing the job executor. On Windows with LiveKit Agents 1.8.13, `job exiting` was logged before shutdown callbacks ran. Use the executor pool's completion event in a version-specific test harness. Check Cloud artifacts separately: the job may have stopped before the artifacts are queryable.

For a side-by-side outage check, run the same scripted call with Cloud only, with a healthy Finchvox copy, and with Finchvox ports refusing connections or accepting them without replying. Keep Cloud telemetry enabled and use the [Python integration](../docs-site/src/content/docs/guides/python-integration.md) to send a separate copy. Test the HTTP listener alone. (The original check also covered the since-removed gRPC port; its numbers below are historical.) Check each enabled Cloud artifact (recording, transcript, logs, traces) for the expected synthetic evidence. The pilot targets were at most 10 seconds of added job closure time and all enabled Cloud artifacts available within five minutes. Set targets before repeating the check on a different deployment.

A read timeout bounded the time spent waiting for an HTTP collector that accepted uploads without answering. The gRPC fix excluded the exporter's own diagnostics from its log stream and set a one-second deadline per trace or log batch. In the Windows retest with LiveKit Agents 1.8.13, Cloud-only job closure took 2.34 seconds and healthy dual capture took 2.44 seconds. Refusing both ports added 3.65 seconds; leaving both silent added 8.21 seconds. All enabled Cloud artifacts were visible within 69 seconds across those four calls. Per-batch limits do not guarantee a whole-job deadline with a large telemetry backlog.

Inspect actual job and trace IDs before changing recording matching. In the 1.8 SDK runs, `job_shutdown`, `session_close`, `session_end_upload`, and `room_disconnect` shared the call's `agent_session` trace. With the Python hook, `on_session_end` and `shutdown_callback` did too, and the Cloud and Finchvox trace IDs agreed. There was no separate cleanup trace to compete for a redirected recording. Preserve matching for valid partial traces.

In Agents 1.9 (seen with 1.9.2 in `lk agent console --record`, December 2026), `job_shutdown` starts from the job's entrypoint span context instead, so `job_shutdown`, `session_end_upload` and `room_disconnect` arrive in a second trace of about 60 ms that carries the same `lk.job_id`. The call catalog already linked it to the call by job ID, but the sessions list and replay worked per trace, so every call showed an empty session after it. Replay now treats a trace linked only by job ID as part of the conversation trace's call: the list hides it, the replay timeline and logs include it, and its own address opens the call. Session ZIPs keep the conversation trace alone, because import accepts one trace ID per archive.

In the release checks, redirected capture worked in a self-hosted LiveKit room on Agents 1.8.9 and 1.8.13. The published-image check on 1.8.13 received a stereo Opus recording, transcript, spans, and logs from a synthetic call. The Python hook was checked on a room call recorded in both Finchvox and LiveKit Cloud and on a terminal microphone call without a room. Redirected capture was not tested in a Cloud room in that run. The [terminal example](../docs-site/src/content/docs/examples/terminal-recording.md) explains what each of `--record` and `record=True` does.

## LiveKit turn telemetry

Found while checking an analyst's review of four `lk agent console --record` calls on Agents 1.9.2 (December 2026) against Finchvox. The analyst's hand-reconstructed numbers were the reference; the Finchvox values below matched them.

- **Restarted replies have no `lk.e2e_latency`.** When the caller keeps talking after a pause, LiveKit drops the draft and answers again; the reply that plays has no end-to-end timing. Those were the slowest replies (2.6 to 4.9 s against a median under 2 s). The report still has `started_speaking_at` and the caller's `stopped_speaking_at`, so Finchvox estimates them from those (agent start minus the latest caller stop since the previous reply) and keeps the estimates out of the stats. The five estimates equalled the analyst's figures to the millisecond. The analysis index uses the same code ([`Metrics.estimated_reply_measurements`](../src/finchvox/metrics.py)): each turn row keeps the measured time and the estimate in separate columns, so "13 of 17 heard replies timed" is an ordinary question. Before that, call 3's slowest reply in the index was 2845 ms against a 4874 ms estimate. A report that arrives after timed spans must re-index the session, which an earlier "spans already have timings" shortcut skipped.
- **An interrupted turn can still be timed.** A reply cut off 0.17 s into playback carried `lk.e2e_latency`, so "measured" must be counted over the same set as "replies the caller heard in full", not as all timings.
- **`lk.playout.position` separates drafts from cut-off replies.** Both have `lk.interrupted`; a dropped draft has position 0.0 and a cut-off reply has the seconds played. The report's chat history contains neither.
- **A transcription delay of exactly 0 is measured.** `audio_recognition.py` computes `max(final transcript time - caller stop, 0)`, so 0 means the final arrived before the caller was judged to have stopped; it appeared on the first fragment of split phone-number turns. Only when `lk.end_of_turn_delay` is also 0 is the turn untimed (the existing adapter rule).
- **A user turn's start can be noise.** LiveKit's own `started_speaking_at` for one call's first caller message was 0.23 s, while the request began at 9.28 s. Finchvox shows the recorded value; a heuristic would hide what LiveKit measured.
- **`tts_request` is the only speech span with text** (`lk.pii.input_text`); `tts_node`, `tts_request_run` and `agent_speaking` never have it. Requests for dropped or cut-off drafts often have no text either.
- **A committed caller turn can be missing from the chat history.** In call 3, «كده» (user_turn `2dbaccaf8be6a51f`, 197.5 s) has a transcript in the trace, so LiveKit committed it, but no history item. The reply in progress had just called the `confirm_order` tool and couldn't be interrupted (the session allowed interruptions, so something marked that reply uninterruptible, such as the tool calling `RunContext.disallow_interruptions()`; the agent's code wasn't checked), and the session had `discard_audio_if_uninterruptible: true`; LiveKit logged `skipping reply to user input, current speech generation cannot be interrupted` and dropped the words (`_user_turn_completed_impl` in `agent_activity.py`). The agent's model never saw them. A `StopResponse` from `on_user_turn_completed` drops a turn the same way. The other two suspects, «جنبه.» and «سلام.», are in the history. `/conversation` adds such a turn as `not_in_history` only when every caller message in the history is linked to its trace turn: a hook can edit a message's text, and an unlinked history message could then be the same turn twice. Text containment would not work as a check; «كده.» also appears inside «قولوا تاني. كده.». When the guard fails, the turn stays out (it is still in the trace and in Metrics → Turns).
- **Interim transcript words aren't in the trace, but the agent can see them.** STT spans record each interim's `transcript_length` only (`audio_recognition.py`, `_on_stt_event`), and interim text reaches the logs only in the "final transcript not received after timeout" warning. `AgentSession` emits the documented [`user_input_transcribed`](https://docs.livekit.io/agents/build/events/) event with `is_final=False` for each interim, so agent code that holds the session could log them with the trace context, and `finchvox.livekit.init(capture_logs=True)` would carry those logs to the Logs tab. Finchvox can't do this for the user: `init()` runs before any session exists, `on_session_end` runs after the call, and the no-code `LIVEKIT_OBSERVABILITY_URL` path runs no Finchvox code in the agent. An opt-in helper that takes the session is possible, but it stores several unconfirmed transcripts per caller turn (misheard digits included) in logs that `allow_pii=False` doesn't redact. Not built: storing them is a privacy decision for the operator, and for the analyst's question (which interim hypotheses led to a wrong number) the lengths and timings already show when and how often the transcript changed.

## Replay and recording integrity

Treat the saved recording and its playback start as a pair. Replacing a report before its audio succeeds must not move the existing recording on the replay timeline. ZIP import publishes through the same DuckDB writer as collector writes. Pipecat compression must retain the source chunks when the recording changes mid-run so the next pass can include late audio.

Verify call identity separately from playback. Use two jobs in the same room and deliver the second report before its trace. A Python report lookup should return `404` and succeed on retry once its trace is available. A redirected recording should wait for that trace. In both cases, confirm the earlier session's evidence stayed intact.

On Windows with LiveKit Agents 1.9.1 and local LiveKit Server 1.14.0, two successive dispatches in one open room produced distinct job and trace IDs. The Python hooks uploaded the correct transcript and decodable audio for each. Reopening both audio endpoints after a third job returned the original bytes. The first two jobs still kept ordinary shutdown steps in their conversation trace. For the third job, a deliberately independent trace emitted after the report upload carried the same job ID and appeared as a separate archive without a report or recording. This is the current trace-based replay behavior. Repeat the check when upgrading the SDK or changing how Finchvox groups evidence.

The [call identity contract tests](../tests/test_call_catalog_contract.py) started with an in-memory reference and now also cover the DuckDB catalog. The agreed scope is one recorded conversation per LiveKit job for automatic matching. The cases exercise early traces, room reuse, no-room jobs, explicit continuation, conflicting IDs, deployment boundaries, and preserved replay aliases.

For seek accuracy, compare the browser player's actual seek position with speech onset in the recording, separately for caller and agent. Choose the tolerance before testing. A successful jump only verifies playback; separately check that a transcript message selects the right trace turn and that repeated or missing text doesn't link to an unrelated span.

For a blind replay check, run two synthetic calls in the same room with neutral labels, one with a longer scripted model delay. Shuffle the order. Give the tester only the dashboard URL, time window, and the question: “Which call had the slower reply? Show the pause in replay and the trace step that shows the wait.” The two recordings in the check had gaps of 1.10 and 4.10 seconds. With a 350 ms seek tolerance, Chrome landed 38–41 ms after caller speech onset and 244 ms before agent speech onset, measured with `ffmpeg silencedetect` at −38 dB and 250 ms minimum silence. A fresh browser-only assistant independently found the slow call and the 3.2-second model step. Human operator usability was not tested.

## Replay performance

Measure archive listing, trace rendering, and audio loading separately. In a local synthetic check, the file-based listing took about 80 ms for 10 sessions, 530 ms for 50, and 2.04 s for 200 (120 spans each, median of five repository calls). Switching to a 350-row Trace view and waiting two animation frames took about 200 ms in one Chrome run. Loading and decoding a 300-second, 28.8 MB WAV took about 2.57 s (median of three loopback loads). These are local baselines, not production budgets. Use the same fixtures for comparison if the relevant path becomes a bottleneck.

## Single-instance on-premises storage

The [current architecture](ARCHITECTURE.md#match-and-store-the-evidence) uses a single embedded DuckDB file and recording files. The [local cutover checks](#duckdb-cutover-verification) passed on that layout. It is the starting point for the first internal shared deployment, which still needs access, load, and recovery verification.

**One Finchvox instance can serve agents and users across your on-prem network without PostgreSQL or ClickHouse.** The network connection is to **Finchvox**. Its databases can still run inside that one process.

```text
LiveKit agents on several machines ── upload ──┐
                                               ├── One Finchvox process
Staff browsers ───────────────────── read ─────┘     ├── DuckDB: call catalog and telemetry
                                                      └── Local disk: recordings
```

Say ten agents finish calls together. They send ten uploads to Finchvox; they don’t open ten database files or connect directly to DuckDB. Finchvox handles the uploads and writes locally. **That can be a production setup** if it handles the expected load and you’ve verified access controls, backups, and restore. Ten is an example, not a tested limit.

- **PostgreSQL** becomes useful if multiple Finchvox instances need to update the same call catalog, or if the deployment needs server-managed failover or point-in-time recovery.
- **ClickHouse** becomes useful if multiple Finchvox processes need shared telemetry storage, or if sustained uploads and heavy analytics outgrow what one DuckDB process can handle.

Revisit SQLite plus DuckDB only if measurements isolate a catalog bottleneck that a split could solve. Choose [recording storage](#recording-storage) separately from the database.

### Process boundaries

A container can run several processes. One Python process can also use multiple cores when native work such as DuckDB queries uses its own threads. An asynchronous interface doesn't make a large query cheap. Measure upload latency, replay responsiveness, and query time under mixed load before adding another process.

Keep DuckDB owned by Finchvox. If an assistant adapter later needs its own process, have it call the scoped API rather than open the database file. A separate process can isolate adapter failures; forwarded queries still use Finchvox resources. Running both processes in one container also couples their resource limits and requires coordinating startup, health checks, and shutdown.

### Small transactions and analytics in one file

**OLTP** is the workload of looking up or changing a few records, such as an upload receipt, deletion marker, or saved dashboard. [SQLite's row-oriented B-trees](https://www.sqlite.org/fileformat.html#b_tree_pages) make those lookups efficient. **OLAP** is the workload of reading a few fields across many rows, such as calculating a month's reply latency from spans. DuckDB stores columns in groups and can skip groups using their minimum and maximum values. Time-ordered data makes those summaries more useful for time-window queries. Both workloads can run in one DuckDB file: the [column layout and indexes](https://duckdb.org/docs/2.0/guides/performance/indexing) affect performance; [transactions](https://duckdb.org/docs/2.0/sql/statements/transactions) determine what commits together and what readers can see.

Keep catalog tables small and keyed. Keep telemetry largely append-only, with typed fields for common filters. Group rows into [bounded bulk inserts](https://duckdb.org/docs/2.0/data/insert) so small catalog updates get a chance to run between batches. Serialize writes that must agree, and let queries use their own connections and consistent snapshots. Cap concurrent heavy queries if they compete with capture for CPU, memory, or disk. Add indexes on large evidence tables only when replay measurements justify their cost.

For example, upload `u-42` sends 800 spans for call `c-17`. Check that the call is live, append the spans, and save the receipt in one transaction. A retry after a lost response can find the receipt without writing the spans again. If deletion commits first, publication must reject the late upload. [Separating the database files](https://duckdb.org/docs/2.0/sql/statements/attach#transactional-semantics) introduces a recovery step between those writes: save pending work durably, apply it idempotently, and distinguish queued evidence from evidence visible in replay.

The [mixed trial](#unified-duckdb-capture-trial) measured uploads, deletions, and queries. It did not measure dashboard saves or access changes. As those features arrive, test them at the expected retained data size and peak load, including checkpoints (when the database folds its write log into the database file). Record queue wait separately from commit time. Set latency and recovery budgets before the test, and verify acknowledged writes, retries, and deletions after a forced restart. Compare with SQLite + DuckDB only if the tuned one-file layout still misses a target that separating the stores could address. Use the same load and durability settings in that comparison.

### Recording storage

Local disk or an attached volume stays the default. S3-compatible storage is the first optional recording backend; Finchvox connects to an existing service rather than running one. DuckDB, pending uploads, and Pipecat chunks stay on local disk. A separate configurable filesystem root would complicate backup and restore. Mounted NFS and SMB shares remain deferred: a missing mount can look like a writable local directory, and storage requests may block during an outage. Verify disconnection and recovery before offering either.

[obstore](https://developmentseed.org/obstore/) backs both: `LocalStore` for disk and `S3Store` for S3-compatible storage behind one [recording store](../src/finchvox/recording_store.py). Publication, upload receipts, and deletion records stay in DuckDB. The [delivery module](../src/finchvox/recording_response.py) serves the same replay URL for both backends and handles `HEAD`, `If-Range`, and single byte ranges. It streams the result of a ranged GET with an exclusive end offset instead of loading the whole range into memory. Consider a backend-specific delivery path only if a benchmark shows a meaningful gain.

How the lifecycle behaves:

- `<data-dir>/recording-store.json` binds the data directory to one target (filesystem root or S3 endpoint, bucket and prefix) and holds no credentials. A different target refuses startup before recovery or serving. A filesystem store may move with the data directory during a restore when its ownership marker proves it is the same store; the binding is rewritten to the new root.
- The store carries a `.finchvox-store` ownership marker. A second data directory cannot claim it, and a bound store with no marker is refused instead of silently re-claimed.
- A short DuckDB transaction records the write before bytes go to storage and reads the current report for an explicit audio upload. A lock for that trace coordinates publication and cleanup outside the DuckDB writer lock. The publishing transaction rechecks deletion and matching and saves the reference, playback start, and size together. A redirected upload commits a receipt for the whole upload, including a report-only upload, so an exact retry cannot undo a later ZIP replacement.
- Recording keys retain canonical lowercase OTLP IDs and encode other imported IDs in a separate namespace. The original replay IDs stay intact. The same namespace governs playback and cleanup, so `Demo` and `demo` cannot share bytes on Windows.
- Deletion hides the call first and wakes the existing cleanup worker. `202` reports pending cleanup and `204` reports completion. An uncertain S3 write stays pending even after a successful delete, because a later completion can recreate the object. Finchvox disables implicit S3 retries so a successful retry cannot hide an uncertain write.
- The database and S3 prefix must carry the same startup marker before cleanup. The [isolated restore procedure](../docs-site/src/content/docs/reference/data-and-privacy.md#restore-s3-recordings-into-a-separate-prefix) copies the backup to a different prefix. The deletion ledger identifies its recording store so an unrelated ledger fails before changing the restored database.

The [store contract](../tests/test_recording_store.py) and [HTTP delivery](../tests/test_recording_delivery.py) suites run against local disk and Moto's S3 emulator over HTTP. The [real-provider runbook](DEVELOPMENT.md#run-the-recording-suites-against-a-real-s3-compatible-server) uses the same tests against a pinned MinIO image. This checks real object storage separately from the emulator.

**Real-provider baseline:** The integration run for the initial recording-store cutover passed **127 tests** with MinIO `RELEASE.2026-12-10T19-06-49Z` (`linux/amd64`) in Docker on Windows, using synthetic calls, loopback HTTP, and a private unversioned scratch bucket. A separate 6 MiB staged upload produced a two-part ETag and returned the expected bytes across the 5 MiB part boundary. The isolated restore refused the live prefix and an unrelated deletion record. Applying the current records offline kept the deleted call out of replay, analysis, and the restored prefix. The retained recording matched its backup byte for byte, its exact trace link worked, and the newer recording in the live prefix still played.

**Integrity retest:** The same pinned MinIO setup passed **144 tests**, including case-distinct ZIP traces, report-and-audio replacement followed by an exact retry, and returning `202` while an in-flight write was blocked. The local and S3 cases check that replay is hidden immediately and that cleanup can later reach `204`. The full Python suite passed **817 tests** with the opt-in Docker check skipped; the rebuilt Linux image passed all eight Docker tests separately. After requiring the original store binding for offline maintenance, 13 focused startup, matching, and restore checks passed. These are synthetic local checks; the provider can still require operator confirmation for an uncertain write.

**Publication recovery:** The [process-kill checks](../tests/test_duckdb_livekit.py) stopped Finchvox after journaling, after the provider stored the bytes, after Finchvox recorded the successful write, and after the replay reference committed. Restart never exposed uncommitted audio; retry published one playable recording. On local disk and MinIO, deletion won over an in-flight replacement, and retries through both LiveKit upload paths left newer ZIP audio intact. The [offline completion test](../docs-site/src/content/docs/reference/data-and-privacy.md#resolve-a-pending-s3-deletion) kept deletion pending while the write was uncertain, even when the object was absent. After the simulated late write settled, operator confirmation and cleanup reached `204` and stayed complete across restart.

Chrome played the same three-second synthetic fixture from both backends. The caller and agent transcript buttons sought to **0.250 s** and **1.250 s**, within **0.13 ms** of the decoded tone onsets. In a separate loopback HTTP check on Windows, both backends streamed a **128 MiB WAV** with the expected SHA-256 checksum. Time to first byte was **24.7 ms** on local disk and **16.8 ms** on MinIO. Peak resident-memory growth in the combined Finchvox and HTTP test-client process was **0.00 MiB observed** and **1.82 MiB**, respectively, sampled every 3 ms. After disconnecting a second request after its first KiB, the response iterator released in about **1 ms** on both. These single-client measurements exclude browser decoding and the MinIO process; they do not establish production limits or compare backend speed.

**Shutdown and database compatibility:** Uvicorn's HTTP drain timeout does not bound application shutdown, which joins the recording workers. The CLI owns both listener signals and enforces the configured deadline on the process. The subprocess check blocks cleanup and verifies that a stalled shutdown reaches the deadline, then restarts and removes obsolete audio without touching the current recording. Startup checks a database-wide version, the table layout, and the write journal before binding to storage. The schema and its version commit together. Move saved calls from unsupported development builds through explicit ZIP exports; offline restore helpers require an existing database.

## Storage contract

**Agreed behavior for storage.** The [call-identity cases](../tests/test_call_catalog_contract.py) run against the in-memory reference and the DuckDB catalog. The broader [shared storage cases](../tests/test_storage_contract.py) still use the in-memory reference. The [current server](ARCHITECTURE.md#match-and-store-the-evidence) uses DuckDB and a recording store; use the real collector and replay routes to catch publication failures that an in-memory test cannot exercise.

All 27 contract cases passed: 11 for call identity and 16 for evidence and publication. The full Python suite passed (672 passed; optional Docker smoke skipped), as did Ruff. The same-room integration test now waits for `livekit_report.json` before reading both files because the current collector moves the audio into place first.

In that baseline, replay and the background index read through the session repository, and the analysis routes called a SQLite reader through a typed interface. Archive imports, recording uploads and replay, analysis reads, and synthetic Pipecat were checked with the full suite (672 passed; optional Docker smoke skipped). This baseline predates the switch to DuckDB described below.

A stand-alone DuckDB 2.0.1 probe on Windows used one file for a call, replay alias, recording reference, two span rows, and an upload receipt. Killing the process before commit left no visible call or spans. Killing after commit preserved both, and retrying kept two spans. A checkpointed database and recording copied to an isolated directory retained the replay alias, distinct nanosecond timestamps, and recording checksum. This checked the engine mechanisms without the Finchvox capture and replay paths or concurrent load.

The first [real DuckDB tests](../tests/test_duckdb_storage.py) use the same file for call matching, raw spans, and report and environment revisions. A read transaction opened before publication kept its earlier view; a new read saw both the alias and spans. Reopening preserved IDs, typed span values, and the active report despite retries. These cases now run with the [standard suite](DEVELOPMENT.md#tests).

On the same Windows host, a storage-only test preloaded 5,000 synthetic calls with 40 spans each and used eight writer and four reader threads. All 24 new calls and 960 spans arrived; the 80 reads counted matches and returned the first 50 from the same read transaction. Replacing repeated span inserts with one DuckDB statement per upload lowered observed upload p95 from 1,035 ms to 204 ms; query p95 was 119 ms after the change. Adding a report and environment snapshot to each new upload gave 489 ms upload and 168 ms query p95 in a separate run. These are initial measurements, not full Finchvox latency: the queries read synthetic raw spans directly, with no HTTP handling, log writes, recordings, or analysis projections.

### Redirected LiveKit HTTP trial

The [DuckDB HTTP tests](../tests/test_duckdb_livekit.py) used the existing LiveKit upload, replay, and analysis routes with a separate data directory. The file-based server and DuckDB trial returned the same transcript, two log occurrences, exact span link and child timings, analysis counts, recording start, WAV bytes, and audio byte range. Repeating exports after restart preserved counts. The trial also linked an early related trace after its call arrived, measured a reply from the report when span timing was absent, and kept a deleted call hidden on retry.

A test killed the DuckDB app process with an acknowledged recording still waiting for traces, then killed it again after the call was readable. Restart preserved replay. Copying just the closed, checkpointed DuckDB file and its recording directory to a fresh location reproduced the evidence with the original path unavailable. This did not test an older backup with later deletion records.

An in-process HTTP load run on Windows seeded 5,000 calls with 40 spans each, then sent 24 new calls with eight writers and 80 queries with four readers. Each upload measured traces, a log, a report and WAV upload, through to the audio becoming visible. The first run took 7,111 ms p95. Inserting derived rows in batches and skipping a projection rebuild when span timings already supply the answer brought the final observed p95 to 3,887 ms for uploads and 107 ms for queries. It hit the 5-second matching and 500 ms query targets on this fixture. All 24 calls finalized. This run used FastAPI's test client and seeded history; it did not measure network transport, legacy import, or the browser player.

The DuckDB-enabled Python suite for the HTTP trial passed (689 passed; optional Docker smoke skipped).

### Unified DuckDB capture trial

**Historical for transport.** This trial and the cutover table below measured the gRPC listener, which has since been removed ([why](#upload-transport-why-grpc-was-removed)); use them as a baseline for the write path, not for upload transport.

The [unified-server tests](../tests/test_duckdb_livekit.py) used real loopback gRPC and HTTP, including Finchvox's Python SDK exporters and the installed LiveKit SDK's redirected uploaders. The same call matched the file-backed baseline for transcript, logs, WAV bytes and range, analysis counts, and exact replay citations. A second job reused the room. Its log and redirected recording arrived first and attached only after the matching gRPC trace arrived. Resending the first job's evidence did not duplicate it or alter the second job.

The migration rehearsal imported synthetic legacy archives without changing the source files. With the originals offline, a LiveKit call still played at `before-cutover`, including its exact span links, recording, and environment snapshot. A saved Pipecat call returned the same trace, transcript, logs, and served WAV; the trial joins old numbered chunks into one WAV. Both replays survived a ZIP download and reimport into a clean store. In Chrome, the caller and agent transcript rows sought to 0.250 and 1.250 seconds on both storage paths, within 1 ms of the decoded audio markers. The cited turn opened on both.

The server recovered an acknowledged queued recording and committed spans/logs after process kills. It also recovered from a kill after hiding a call and before removing its files. An isolated copy made before the deletion reproduced the later deletion when the exported ledger was applied offline: replay, search, and recording bytes excluded the call and its related trace; the other call survived. Reapplying the ledger and retrying the deleted call's uploads did not restore it. The rehearsal used an explicit ledger exported from the later store. An operator needs a current independent ledger before serving an older restore; there is no automated backup or ledger shipping in this trial. A failed recording replacement kept the previous bytes and their playback start. A successful retry switched both together, and startup removed the unreferenced version.

A mixed loopback run on Windows seeded 5,000 calls with 40 spans each, then ran eight upload clients, four query clients and one deletion client. All 24 calls finalized and all eight selected calls were removed. The 80 queries included grouping about 200,000 spans. In the final run, known-ID gRPC plus HTTP uploads took **1.26 s p95** (2 s limit); redirected HTTP took **2.41 s** (5 s limit); queries took **52 ms** (500 ms limit). Every gRPC export met the SDK's 1-second per-request deadline. Reading a new call's trace, logs, and audio took **147 ms**; deletion took **794 ms**. Writer wait was **521 ms**, work inside the transaction **92 ms**, and the commit itself **9 ms**. Skipping deletes from projection tables when inserting a new session shortened the write path. Repeat at expected retention and with access and dashboard writes when they arrive. This fixture did not simulate power loss or sustained ingestion.

The results supported choosing one embedded DuckDB file. `finchvox start` now uses DuckDB directly. Use a clean data directory; the server has no upgrade path from the preview stores. Explicit ZIP import/export remains available. ClickHouse is a separate server option to validate when needed.

In a later retest with the server defaults, the Sessions list went from **10.6 s to 101 ms** on the 5,000-call fixture after reading stored summaries instead of rebuilding them from each trace. The list still scans the summaries. The run completed all 24 uploads and eight deletions: known-ID gRPC and HTTP uploads took **1.51 s p95**, redirected HTTP **2.75 s**, and queries **84 ms**. An earlier run hit the SDK's one-second gRPC deadline, so repeat the load check when changing the write path.

### Storage integration layers

An independent review recommended keeping the two seams that already exist: [ReplayRepository](../src/finchvox/session_repository.py) for replay routes and [AnalysisReader](../src/finchvox/analysis_types.py) for `/api/v1`. The collector takes plain OTLP export callables, so it does not name a database. [DuckDBCapture](../src/finchvox/duckdb_capture.py) and [DuckDBReplay](../src/finchvox/duckdb_replay.py) implement those seams behind concrete classes. Do not add a generic SQL or ORM layer.

Call identity is not yet typed as a port. The [DuckDB catalog](../src/finchvox/duckdb_catalog.py) and the [in-memory reference](../tests/call_catalog_fake.py) already share the same method signatures, and [contract cases](../tests/test_call_catalog_contract.py) run against both. When a real second backend exists, a small `CallCatalog` protocol can be extracted from those signatures. Leave `write()`/`read()`, table DDL, DuckDB batch inserts, log ordering, turn-evidence SQL, and the deletion ledger as engine-specific code.

Do not define a shared `transaction()` method. DuckDB's single transaction spanning identity, telemetry, receipts, and analysis rows is a property of the engine. [ClickHouse multi-table transactions](https://clickhouse.com/docs/guides/developer/transactional) are experimental, need Keeper and specific table settings, and are unsupported in Cloud. If selected, ClickHouse would become the authoritative telemetry store; the catalog database is a separate choice. Stage telemetry and bytes durably, then commit a small catalog update that names the committed batches, identity links, artifact reference and playback start, analysis revision, and tombstones. Reads must select explicitly committed batches at one revision; a sequence cutoff could expose a later batch whose rows arrived before an earlier batch's receipt. [ReplacingMergeTree](https://clickhouse.com/docs/engines/table-engines/mergetree-family/replacingmergetree) deduplicates at merge, so reads need `FINAL` or version filters.

Engine-agnostic tests already cover call identity, publication and retry rules, one revision per read, deletion rules, replay/analysis response shapes, and Pipecat compatibility. For ClickHouse, run the contract against the real backend. A crash between staging and catalog publication must leave the batch invisible; retry must publish it once, and the deployed query path must see it once publication is acknowledged. Check version deduplication, artifact durability, deletion, and restore separately. The shared `build_analysis_records` projection and platform adapters can be reused unchanged.

### Ownership

| Logical owner | Records and operations |
|---|---|
| Call catalog | Trusted deployment key, stable call ID, trace membership and replay aliases, artifact references and playback start, committed batch receipts, and deletion records. Resolve identities and supply one publication and scope view for a read. Future access policy and saved dashboards belong on this side of the boundary. |
| Telemetry | Raw spans, logs, reports and transcripts, environment snapshots, and usage evidence. Stage evidence, read a trace or a catalog-resolved set of traces, answer typed analysis queries, and purge selected evidence. Rebuild reply and usage rows from the same evidence revision. |
| Artifacts | Recording, attachment, and export bytes. Write immutable versions, read bytes (including playback range reads), and delete owned versions. Distinguish an unavailable store, a missing referenced file, and a call with no recording. |

These are data boundaries. SQLite + DuckDB and a single DuckDB file both have to honor them. Platform normalization and projections stay above engine-specific SQL; reuse [the current projection](../src/finchvox/analysis_records.py). The application coordinates evidence, catalog, and artifact operations. Authorization stays outside telemetry. ZIP archives are the explicit import/export format.

### Identity and evidence

Each published `(deployment_key, trace_id)` belongs to one call. The collector supplies the trusted deployment key; the SDK's `deployment_id` is a label for analysis. Resolve an existing trace in its deployment first, then use an unambiguous LiveKit job ID there to link a related trace. Automatic matching assumes one recorded conversation per job. An application with several conversations in one job needs an explicit identifier. A different job starts a new call unless the application explicitly identifies a same-deployment continuation. Room information alone never links evidence. Leave uncertain evidence unattached, including a recording that cannot be pinned to the trace needed for playback. Conflicting hints cannot move published links. Job-only matching stops when two conversation traces claim one job. An explicit correction within the same deployment and access boundary updates membership and affected artifact references together and records the mapping change. Splitting a call also requires explicit assignment of any evidence held only at call level.

Span identity is `(deployment_key, trace_id, span_id)` and parent lookup stays within the trace. Keep old replay aliases and exact `/sessions/{session_id}#trace?span={span_id}` links. Import attachments as saved; never regroup a legacy archive using room aliases. If two deployments use the same trace ID, assign distinct replay aliases. Reserve aliases after deletion so an old link cannot start pointing at another call. The existing [`/api/v1` session dataset](../docs-site/src/content/docs/reference/analysis.md#how-to-read-results) still counts saved traces; a multi-trace call does not change that counting unit.

| Evidence | Shared behavior |
|---|---|
| Spans | First published copy wins. Use record order within one batch. Separate identical retries, conflicts, and validation rejections. Preserve legacy spans without IDs by deterministic archive record keys; these keys never become replay span IDs. |
| Logs | Scope a source-provided event ID, such as OpenTelemetry's [`log.record.uid`](https://opentelemetry.io/docs/specs/semconv/general/logs/#log-record-attributes), to deployment and emitting source. Otherwise key by a canonical digest of the original export envelope and the entry's position. An exact retry collapses; two identical entries in one envelope survive. Without a source ID, regrouped exports cannot reliably deduplicate. |
| Reports and environment | Keep revisions and retry identity scoped to the resolved target and evidence kind. A replayed payload cannot replace a newer revision. Deliberately publishing old content again requires a fresh explicit revision ID; reusing that ID with different content is a conflict. Replace derived rows when the selected inputs change. |
| Values and order | Preserve raw typed values and source timestamp precision. Use integer UTC nanoseconds at the interface for normalized timestamps; avoid a conversion through floats or microsecond-only timestamp types. A missing measurement stays null; zero is a valid measurement. Sort raw reads by recorded time with nulls last, then stable identity; for logs use observed time when event time is absent. Preserve the current public analysis sort and window rules. |

**Compatibility finding:** The current [report timestamp helper](../src/finchvox/livekit_report.py#L32) converts an imported integer through a float. In the check, `1796893200123456789` came back as `1796893200123456768`. Preserve raw report fields and use integer arithmetic for values already in nanoseconds when implementing new storage.

### Publication, reads, and deletion

Scope a stable batch ID to the collector deployment. A committed receipt describes the accepted subset, with separate duplicate, conflict, and rejection counts. Never acknowledge a commit before its evidence, call links, and projections are durable together. A queued recording acknowledgment confirms only a durable pending upload and its bytes. Publish the new recording reference and playback start together; an interrupted replacement leaves the old version playable.

With separate stores, stage rows and bytes, verify they are durable, and publish their batch and links through the catalog. At publication, recheck conflicts and rebuild projections if relevant evidence or membership changed during staging. A read selects explicitly committed batches; using a sequence cutoff alone can expose unfinished work when a later batch commits first. Recovery can complete a verified stage or abandon it and accept a retry. One DuckDB file can use a transaction to implement the same behavior. Use a single catalog view for membership, scope, rows, totals, and groups in a read. Bind cursors to the query, effective scope, and revision; reject stale continuation and restart at page one.

Deletion first hides the call and records its retired trace IDs and unambiguous job IDs durably. New reads, links, downloads, and counts must exclude it from that point. Recheck deletion before publishing a batch so a late retry cannot recreate the call. Do not block the room. Resume cleanup of telemetry, pending work, and recording versions until all are gone from the live stores. An unacknowledged batch interrupted by deletion can be retried for surviving targets. An older restore must apply later deletion records before serving any reads.

**Follow-up checks:** Repeat at projected retention with larger traces and future access and dashboard writes. Run the same cases through ClickHouse with real backend stops if that option is implemented. Build a split embedded layout only if a measured limitation calls for it.

### DuckDB audit follow-up

Synthetic probes reproduced the following issues against the DuckDB default. The fixes keep the existing route interfaces and exercise publication through the [real DuckDB](../tests/test_duckdb_livekit.py) and [recording upload](../tests/test_livekit_recording_upload.py) routes.

| Finding before the fix | Behavior verified after the fix |
|---|---|
| A rejected span could establish a LiveKit job match | [Capture](../src/finchvox/duckdb_capture.py) classifies spans before using them to match calls. A rejected copy leaves the original span intact and the auto-report endpoint returns `404` until valid evidence establishes the match. |
| A redirected report with `chat_history.items: null` received `202`, then stopped the worker with `TypeError` | The [receiver](../src/finchvox/collector/livekit_recording.py) returns `400` for the malformed upload and discards an invalid report already in the queue. A later valid upload attaches and shutdown completes in both cases. |
| Trace-ID audio returned `200` while its trace returned `404` | [Replay](../src/finchvox/duckdb_replay.py) resolves both finalized audio and chunks through the saved replay trace. Early audio stays unavailable across restart; it plays at the saved start once its trace is published. |
| The logs endpoint returned a later observed-only log first for `limit=1` | The route preserves repository order. DuckDB uses observed time when event time is missing; the limited response returns the earlier event. |

The old retired-alias URL now stays `404`; a synthetic trace using that retired alias as its own ID is rejected too. Preserve the retired URL and revisit the separate trace/alias collision when changing identity allocation. The [integer timestamp rounding](#identity-and-evidence) also still reproduced: the report helper lost 21 ns on the recorded sample. The audio route now uses a direct lookup; report and environment reads can still load unrelated replay data.

### DuckDB cutover verification

The DuckDB cutover candidate (`9e94acc`) passed **680 Python tests** with one optional Docker test skipped. Ruff, lockfile, and docs checks passed. The separate end-to-end check used a Linux `amd64` image built locally from the same source tree as the wheel. Both artifacts started with clean data directories and preserved LiveKit and Pipecat replay through explicit ZIP import/export, exact span links, counts, and deletion after restart. The image also received real redirected SDK uploads and loopback gRPC. Chrome opened the cited span and sought to **0.250 s** and **1.250 s** on both artifacts, within **0.13 ms** of the decoded markers. An installed-wheel rehearsal restored an older backup with the current deletion ledger: the deleted call stayed absent from replay, audio, and analysis; a retry was rejected and the retained recording kept its checksum. These checks used synthetic calls. See the [release checklist](DEVELOPMENT.md#local-analysis-release-checks) and [operator restore guide](../docs-site/src/content/docs/reference/data-and-privacy.md#restore-an-older-backup) to repeat them.

The final mixed loopback retest used 5,000 calls, eight upload clients, four query clients, and one deletion client. Both fixtures completed all 24 uploads and eight deletions; each gRPC request stayed within its one-second deadline. The total across two sequential gRPC requests can exceed one second. The larger fixture doubled both the seeded span count and the spans sent per upload.

| Check | 40 spans per call | 80 spans per call |
|---|---:|---:|
| gRPC plus known-ID HTTP upload, p95 | 1.27 s | 1.55 s |
| Redirected HTTP upload, p95 | 2.48 s | 2.76 s |
| Query, p95 | 52 ms | 56 ms |
| Sessions list, one read | 89 ms | 73 ms |
| Writer wait, p95 | 562 ms | 705 ms |
| Transaction work / commit, p95 | 91 ms / 8 ms | 122 ms / 12 ms |

The workloads remain local baselines, not capacity limits. Repeat at the expected retention and with permission changes or dashboard writes when those features arrive.

## Local analysis performance

**Questions and the analysis rebuild (December 2026, DuckDB, same machine as below).** A store of 500 synthetic calls (one trace each, 40 agent turns and 120 steps per call: 20,000 turn rows and 60,500 span rows) took 23–33 s to rebuild the analysis tables at startup, about 50–70 ms a trace, so startup logs progress every 100 traces. The 4 real calls took 0.5–0.7 s. Each catalog example answered in 13–64 ms on that store, and a question over all 20,000 turns with a 95th percentile, a share, the five slowest and totals took 97 ms. Every dataset computes the call's start by joining all trace rows, so a question reads every row; at roughly 100 times below the 10-second limit, that wasn't worth optimising. If questions approach the limit as stores grow, first select the calls that started in the window (a call that started in the window has a trace that started in it) so DuckDB can skip data. The scripts were private, with synthetic data only.

**Historical baseline:** The results below used the retired flat-file archive and SQLite analysis index. Use the [DuckDB retest](#duckdb-cutover-verification) for the current layout.

Set the archive size, concurrency, and pass limits before measuring. Use the same time window and reply threshold for the file scan and indexed query, and compare both the count and the ordered first page. Measure the first query after the index is ready separately from repeated queries; that first query may still benefit from the operating system's file cache. Test upload finalization with and without indexing, and exercise automatic job matching as well as uploads with known trace IDs.

The local run used Windows, a Ryzen 7 6800H with 15.2 GiB RAM, 5,000 synthetic archives with 40 spans each, eight simultaneous uploads, and four query clients. p95 is the time at or below which 95% of observations fell. The file scan and indexed query both found 1,250 sessions with a reply over three seconds and returned the same first 50 session IDs.

| Check | Measured | Local test limit |
| --- | --- | --- |
| Equivalent search | 19.12 s then 18.58 s for file scans; 34 ms for the first indexed query; 37 ms warm p95 | 1 s first indexed query; 250 ms warm p95 |
| Queries during uploads | 65 ms p95 with known trace IDs; 55 ms with automatic matching | 500 ms p95 |
| Late reports | All 24 visible within 0.50 s of upload acknowledgment | 5 s |
| Index size and startup | 96.65 MiB including SQLite side files; 118.3 s to build, 8.31 s to reopen and reconcile | 128 MiB; 120 s to build |
| Known-ID upload finalization | 397 ms p95 with indexing and readers, 368 ms without indexing; all 24 attached in each condition | 2 s p95; at most 750 ms added |
| Automatic report matching and recording | All eight attached to the correct jobs; 2.92 s p95 | 5 s p95; no lost artifacts |
| Collector stop after load | 0.56–1.10 s | 5 s; at most 1 s added vs. the control |

Automatic report matching originally blocked query traffic. Running separate scans in worker threads kept queries responsive, but still hit the SDK's five-second read deadline. Sharing one scan for reports that arrive together avoided repeated archive reads. The initial index build was close to its limit; repeat the check if the matching code, index, archive size, or concurrency changes. These are measurements for one machine and test workload.

## Local analysis release verification

`0.0.20` was verified on its final code (16 December 2026, including the first-admin and sign-in changes) as a wheel installed in a fresh environment and as the Docker image, using a synthetic call sent by the LiveKit SDK's own uploaders (`tests/livekit_cloud_uploader.py`, a 4-second tone as the recording, a `booking_confirmed` measurement and a `prompt_version` label):

- **Upgrade.** `0.0.19`, run from `b5c4eb1`, received the call; its browser cookie, timing key and content key were made over HTTP. It was then stopped without a clean shutdown. The `0.0.20` wheel opened the same folder, logged the analysis rebuild (one trace, under 0.1 s), and printed no setup code. The old cookie and both keys still worked, and the recording and transcript were unchanged. The rebuild found the measurement and label that `0.0.19` had stored but not read.
- **Clean install.** The call's session ZIP, imported into a new data folder, gave the same answers. [HTTP and CLI](../docs-site/src/content/docs/reference/analysis.md) agreed on four questions (measurements by label, calls by release and label, agent turns, measurement rows), and `finchvox span` opened the exact cited `function_tool` span. After a delete and a restart, the call was absent from the list, from analysis and from the audio route. A browser opened the cited span's replay link on that step and played the recording; that ran on the build before the sign-in changes, which don't touch replay.
- **First admin from configuration.** The wheel, started with `FINCHVOX_ACCESS__FIRST_ADMIN` and a password file, printed no setup code, kept it out of the log file, and the admin signed in.
- **Suites.** 1,009 Python tests passed (2 skipped), plus the real-SDK compatibility tests (29), the Docker smoke test (8) and 10 docs tests.
- **Live worker.** A `liveket` console call on LiveKit Agents 1.9.2 recorded a measurement in a real tool and carried program labels to the call (`calls_active` 1 for its branch).

Not covered: a LiveKit room call into the image.

Historical baseline: the unpublished `0.0.18` candidate (`8b23827` plus fixes) also passed a scripted LiveKit Cloud room call into the image; Chrome played the 13.74-second recording and opened the cited model span, and Docker restart preserved both. Use the [release checks](DEVELOPMENT.md#local-analysis-release-checks) to retest a new build.

## Dependency upgrade verification

FastAPI moved from 0.165.0 to 0.166.0, and LiveKit Agents moved from 1.8.13 to 1.9.1. The SDK upgrade moved both LiveKit API and Protocol to 2.0.1. The [standard suite and Ruff](DEVELOPMENT.md#tests) passed after each upgrade (645 passed; the opt-in Docker smoke test was skipped). After the SDK upgrade, the docs build and 10 docs tests passed, as did 18 upload and recording tests on the minimum supported SDK, LiveKit Agents 1.8.9. The [local room check](#replay-and-recording-integrity) verified the upgraded SDK against a running LiveKit server. Repeat the corresponding checks when either dependency changes.

## Docker image size

**Historical baseline.** On `python:3.13-slim`, using plain Uvicorn reduced the image from 201 MB to 177 MB without changing the measured 1.2-second startup. Skipping precompiled Python bytecode took it to 165 MB and 2.0 seconds. Alpine took it to 105 MB and 1.9–2.2 seconds, with the tradeoff of a different C library and fewer compatible package builds. The optional ffmpeg build was about 625 MB. These sizes describe the test builds.

All four builds served the UI and accepted a span. Plain Uvicorn kept the Debian base and startup time. Its optional faster event loop and HTTP parser only affect HTTP traffic; they do not affect gRPC, and their impact on concurrent uploads is unmeasured.
