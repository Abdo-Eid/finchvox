# Changelog

All notable changes to **Finchvox** will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.0.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

### Changed

- **Breaking:** `finchvox.livekit.init()` names the service `livekit-agents` by default, as LiveKit's own uploads do, instead of `livekit-agent`. Calls from both LiveKit routes now group together by `service_name` in analysis; pass `service_name=` to keep a name of your own.
- `finchvox.livekit.init()` leaves `allow_pii` to LiveKit when you don't pass it, so `LIVEKIT_TELEMETRY_ALLOW_PII=0` now strips conversation content from spans. Without that setting, content is kept as before.
- `finchvox.livekit.init()` stamps the job and room IDs on every span, as LiveKit does when it uploads. Before, a self-hosted or terminal call on the Python route carried them only on the few spans that set them explicitly.
- **Connect a LiveKit agent** has a table of what differs between the no-code and Python routes.

## [0.1.0] - 2026-12-18 — Assistants over MCP and a stable API

### Added

- A read-only `/mcp` endpoint lets assistants find and inspect saved calls. **Numbers only** keys get analysis and setup; **Everything** keys also get transcripts, exchange evidence, and whole recordings. Questions and call reads share one limit with `/api/v1`, two at a time per account and four per server, so uploads keep running. See [Connect an assistant](docs-site/src/content/docs/guides/connect-an-assistant.mdx).
- **Connect an assistant** creates separate named keys for assistants and scripts. See when a key first reaches Finchvox and revoke it without affecting the others. Existing sign-ins and keys are kept during the accounts upgrade.
- The LiveKit call summary shows the call's release, models, turn settings, reply counts, interruptions, dropped drafts, slowest reply, and recording availability. A content key can also read recorded instruction excerpts. See [Check a call's setup](docs-site/src/content/docs/guides/read-a-call.md#check-a-calls-setup).
- `GET /api/v1/sessions/{id}/exchanges` puts one LiveKit caller turn, its agent replies, model drafts, speech requests, tools, logs, and reply timing in one record. It marks links inferred from time and keeps the saved transcript and playback evidence distinct. See [Read the evidence for an exchange](docs-site/src/content/docs/guides/read-a-call.md#read-the-evidence-for-an-exchange).
- `GET /api/v1/sessions/{id}/transcript` returns one line per turn with its start and end in the recording, the speaker's channel when known, and an FFmpeg command to cut the turn. Missing values include a reason. MCP's `read_exchanges` returns the same lines. See [Read the transcript and cut a turn](docs-site/src/content/docs/guides/read-a-call.md#read-the-transcript-and-cut-a-turn-from-the-recording).
- Errors from `/api/v1` carry a `code` next to the message, such as `query_too_slow` or `invalid_request`, so a program can tell a question that ran too long from a malformed one; both still answer `422`. See [Errors](docs-site/src/content/docs/reference/analysis.md#errors).
- `/openapi.json` describes the answers of the summary, transcript and exchanges routes, and the audio formats of the recording route, so a client can be generated from it. The answers themselves are unchanged.

### Changed

- **Breaking:** the stable API for integrations is `/api/v1`. A call's recording moved from `/api/sessions/{id}/audio` to `/api/v1/sessions/{id}/audio`, which needs an Everything key or a browser sign-in. The routes under `/api/sessions/` now serve only the replay page and can change in any release; to list calls, ask `POST /api/v1/query` on the `calls` dataset.
- **Breaking:** the ZIP import limit is `server.max_import_mb` (`--max-import-mb`, `FINCHVOX_SERVER__MAX_IMPORT_MB`) instead of `collector.max_upload_mb`, which read as if it limited agent uploads. The `collector` section is gone. Settings removed before 0.0.20 (`server.grpc_port`, the `shared` section) are now reported as unknown settings rather than by name.
- An agent's upload key no longer expires after a year; it ends only when it is replaced or the agent is stopped. The accounts upgrade extends existing upload keys too, so deployed agents don't stop uploading a year after setup.
- **Breaking:** the Python integration sends its session report to `POST /ingest/v1/livekit/session-report`, a versioned address, instead of `/ingest/livekit/session-report`. Upgrade the server and every agent's `finchvox` package together: an agent with the older package gets `404` for its report.
- **Breaking:** the CLI reads its key from `FINCHVOX_API_KEY`, which takes a Numbers-only or an Everything key, instead of `FINCHVOX_TIMING_TOKEN`.
- **Breaking:** in MCP, `read_exchanges` returns `evidence_revision` and `read_exchanges` and `get_recording` take it under that name, and `inspect_call` no longer takes a `revision` (its paging cursor already pins the evidence).
- The database file is `finchvox.duckdb` instead of `evidence.duckdb`. The first start renames the file in an existing data directory; the offline `finchvox sessions` commands read either name. Update backup scripts that name the file.
- The call database now upgrades in place: a later version that changes how calls are stored migrates the tables at startup, in one transaction, instead of asking for an export and a fresh directory. A database written by a newer version is refused unchanged.
- A signed-in browser can call the analysis API (`/api/v1/`) like a key, so a page can ask questions across calls; `POST` needs the same origin. With a browser sign-in, the call summary includes the voice agent's instructions, as replay does. `/mcp` still takes assistant keys only.
- The docs home page and overview present the three jobs: replay one call, ask across calls, and let an assistant investigate. Analysis is split into three pages: **Ask questions across calls**, with a new notebook section that turns answers into pandas tables; **Read one call**; and the **Analysis API reference**, which opens with the two kinds of access and one table of the stable `/api/v1` routes, with what each returns and the access it needs. **Connect an assistant** and **Label and measure calls** are their own guides.
- A valid Numbers only key asking for call content now gets `403` with a message naming the access it needs, instead of `401 Browser sign-in required`, so a client doesn't take it for a dead key.
- The README quickstart starts the published image with `docker run` instead of building from a checkout. Release tags publish a versioned image, such as `ghcr.io/abdo-eid/finchvox:0.1.0`, next to `main`.
- **Breaking:** analysis sums, averages, minimums, maximums and percentiles return `value`, `measured` and `of`. Questions repeat their time window and warn about small samples. Catalog version 3 can show one dataset, and unknown fields can suggest a catalog name. See [How to read results](docs-site/src/content/docs/reference/analysis.md#how-to-read-results).

### Fixed

- Arabic call text reads right to left in the transcript, trace inspector, and logs.
- `/openapi.json` reports the installed Finchvox version. It always said `0.1.0`, whichever release was running.

### Removed

- The sessions page no longer has the **Caller + agent turns** column, and **Breaking:** `GET /api/sessions` no longer returns `trace.turn_count`. It added caller turns, replies and dropped drafts together, so a call where the caller heard 17 replies showed 54. **Metrics → Turns** in a call has the split, and the analysis API's `turns` dataset counts them across calls.
- A data directory last opened by 0.0.19 no longer upgrades directly. Start 0.0.20 on it once, then this version. Finchvox now refuses the 0.0.19 folder without changing it and names the release to start first, instead of carrying the one-time upgrade code. See [Start with a clean data directory](docs-site/src/content/docs/reference/data-and-privacy.md#start-with-a-clean-data-directory).

## [0.0.20] - 2026-12-16 — Questions across calls, measurements and labels

### Added

- Questions across calls choose their calculations when asked. `POST /api/v1/query` takes a list of `metrics` (`count`, `count_distinct`, `sum`, `avg`, `min`, `max`, `p50` to `p99`, `share` of rows meeting a condition, and the `slowest` or `fastest` rows with links), up to two `group_by` fields, and `totals`. Every answer says how many calls were active in the window and how many had matching rows. For example, one question gives the 95th-percentile reply time per release, the share over 3 s, how many heard replies LiveKit timed, and links to the slowest. The catalog lists the calculations each field allows and has examples. See [Ask a question across calls](docs-site/src/content/docs/guides/ask-across-calls.md#ask-a-question-across-calls).
- Analysis now covers models and tokens: steps carry the provider, requested and answering model, input and output tokens, finish reason, and interruption source, so token use by model or release is one question.
- A content key also works on the analysis API, so an AI agent needs one key both to find the calls worth reading and to read them. A timing key still can't read call content.
- Agents can record facts Finchvox can't see, such as `booking_confirmed` when the till accepts an order, and count them across calls in the new `measurements` dataset. For example, a restaurant that ships a new prompt can ask whether it lost orders. One question gives the bookings per release, next to every call active on that release: 40 of 52 calls booked on the old release against 29 of 50 on the new one (invented numbers). The calls without a booking can then be opened in replay to hear why. A measurement is a `finchvox.measurement` span event added with the OpenTelemetry API inside a tool or `on_session_end`, so it works on the default `LIVEKIT_OBSERVABILITY_URL` hookup without the Finchvox package; `finchvox.livekit.record_measurement()` adds the same event and never raises. Nothing is declared in Finchvox first: a new name is just a new event. An order ID is only ever counted (`count_distinct` on `business_id`), so a retry recorded twice counts once and a question can't look an ID up. Its labels can be grouped as `labels.<key>`, and Finchvox skips events that break the rules instead of failing the upload. See [Count what your agent confirms](docs-site/src/content/docs/guides/label-and-measure.md#count-what-your-agent-confirms).
- Labels: names an agent gives its calls, such as a prompt version, an environment or an A/B variant, to compare them in analysis. Any attribute named `finchvox.label.<key>` becomes a label on every dataset, asked as `labels.<key>` like any field, with `calls_active` per group. A label set on the call or wider gives a rate (29 of 50 calls booked); one set only on a measurement gives counts, and its group's `calls_active` is `null` because the calls don't carry it. Set it for the worker (`OTEL_RESOURCE_ATTRIBUTES`), for the program (`finchvox.livekit.init(metadata=...)`, or LiveKit's own `set_tracer_provider(..., metadata=...)` with no Finchvox code), for one call (an attribute on any step), or on a measurement; the narrowest wins, and two steps that disagree leave the call unlabelled rather than wrong. Labels follow one set of shape rules, the same as measurement labels; a malformed one is dropped and counted in the catalog's `labels_dropped`. Finchvox doesn't inspect label values: anyone with a timing or content key can read them, so keep personal data out and put per-record values in a measurement's ID, which is only ever counted. Only the prefix opts a value in, so other span metadata, such as `agent.version`, is never read. See [Label calls](docs-site/src/content/docs/guides/label-and-measure.md#label-calls).
- The release is best stamped by the build: `OTEL_RESOURCE_ATTRIBUTES=service.version=<commit>` names every deploy with no manual bump, the on-premises counterpart of LiveKit Cloud's deploy versions, and LiveKit's own uploader keeps it. The LiveKit example's image does this (`--build-arg GIT_SHA=…`), and both example files label their calls with a prompt version instead of the old `agent.version` attribute Finchvox never read. A second example, `examples/livekit/agent_no_package.py`, runs the same agent with no Finchvox code through `LIVEKIT_OBSERVABILITY_URL`. See [Name each release](docs-site/src/content/docs/reference/livekit-capture.md#name-each-release).
- When a LiveKit upload says the job asked for PII redaction (the Cloud project setting or `record={"redaction": True}`), Finchvox logs a warning that it stores the transcript and recording as received. LiveKit masks content on LiveKit Cloud's servers, not in the agent, so on a self-hosted setup nothing masks it. Before, Finchvox stored such uploads silently. The docs say how to keep transcripts and audio out instead: `record={"transcript": False, "audio": False}`. See [Choose what LiveKit uploads](docs-site/src/content/docs/reference/livekit-capture.md#choose-what-livekit-uploads).

### Changed

- **Breaking:** the analysis API's datasets are now `calls`, `turns`, and `spans`, replacing `sessions` and `replies`. A `calls` row is a whole call, not a trace, so a call with LiveKit's separate shutdown trace counts once. A `turns` row is a caller or agent turn with what the caller heard (`spoken`, `partly_played`, `abandoned`), LiveKit's reply time and Finchvox's estimate in separate columns (empty, not zero, when missing), and the stage timings. The summary columns added one question at a time (`measured_reply_count`, `max_reply_latency_ms`, `estimated_reply_count`, `heard_reply_count`, `timed_reply_count` and the rest) are gone; each is now a question on `turns`. `mode` is gone too: a request with `metrics` returns groups, and `{"function": "count"}` replaces `mode: count`. The catalog is version 2. Every dataset selects rows by when their call started.
- Each analysis question has a 10-second limit on its own reader, so a heavy question is stopped with a `422` that asks for a shorter window, instead of slowing uploads.
- Upgrading no longer asks for a clean data directory when a version changes the analysis tables. Finchvox rebuilds them from the saved calls at startup in one transaction and logs its progress; calls, recordings, accounts, and keys are not changed. A 0.0.19 data directory opens as it is. The accounts and keys tables now carry their own version and are only ever migrated in place, so a later upgrade can't sign people out or invalidate an agent's upload key; Finchvox refuses, without changing anything, accounts tables written by a newer version. See [Start with a clean data directory](docs-site/src/content/docs/reference/data-and-privacy.md#start-with-a-clean-data-directory).

### Security

- The first admin can be named in the configuration instead of claimed with the printed setup code, which on a server often lands in logs others can read (`docker logs`, a log collector) while it's valid. With `access.first_admin` and its password, given directly (`access.first_admin_password`) or, like PostgreSQL's `POSTGRES_PASSWORD_FILE`, from a file (`access.first_admin_password_file`), the first start creates that admin and prints no code. Each is also an environment variable, such as `FINCHVOX_ACCESS__FIRST_ADMIN`. The settings are used only while no account exists, so the password file can be deleted afterwards; a missing file or a password outside 15 to 128 characters stops startup. `finchvox config show` hides the password. Without them, the setup code works as before. See [Create the first admin from the configuration](docs-site/src/content/docs/reference/settings.md#create-the-first-admin-from-the-configuration).
- Anyone who could reach the sign-in page could lock the whole team out of signing in: Finchvox allowed 40 sign-in attempts a minute for the whole server, so 40 wrong passwords a minute from one script blocked everyone. Wrong passwords now count per account: after 10 within a minute, only that account answers **Try again in one minute**, and other accounts, signed-in people, and keys keep working. Attempts count when they arrive, so ones sent at the same moment can't slip under the limit, and password checks run on two threads of their own, so a flood of wrong sign-ins no longer slows uploads and replay (in a local test with 100 at once, the slowest page read took 0.12 s instead of 2.9 s). Setup, invite and reset codes are no longer limited, since each is a long random code checked before any password work.

## [0.0.19] - 2026-12-16 — Accounts and authenticated uploads

### Added

- A **content key** lets an AI agent read calls without a browser. The agent sends it as `Authorization: Bearer` and can make the same `GET` reads under `/api/` as its owner's replay page, including audio and the session download. It can't open pages, write, create keys, or invite anyone. Reads are audited as `<account> (content key)`. It lasts 30 days and ends on revoke, password reset or account removal. Before, an agent had to post the sign-in or invite form with an `Origin` header and keep the cookie. See [Connect an assistant](docs-site/src/content/docs/guides/connect-an-assistant.mdx).
- `finchvox sessions list` and `finchvox sessions export <id>... | --all --output <folder>` read saved calls straight from a stopped data directory and write each as the same ZIP the session page downloads, so several calls can be saved at once or by a script. Each export is audited as `zip_download` by `offline-cli`. See [Move or remove a session](docs-site/src/content/docs/reference/data-and-privacy.md#move-or-remove-a-session).
- A short-term server log: `finchvox start` also writes its messages and request lines to `<data-dir>/logs/finchvox.log`, so the last few hours can be read after the terminal is closed. It keeps INFO and above, at most three files of 1 MB, and nothing older than 24 hours; upload keys and one-time codes are removed as in the terminal. Turn it off with `server.log_file: false`. See [the server log file](docs-site/src/content/docs/reference/settings.md#the-server-log-file).
- The audit log records reads of a call's content through the API (`/trace`, `/raw`, `/conversation`, `/logs`, `/exceptions`, `/audio`) as `content_read`, so an agent reading a call is recorded like a person opening it. One entry per account and call every 15 minutes; opening the replay page counts as that read.
- The Team page lists each person and agent as a row with its own buttons (**Reset password**, **Remove**, **New invite link**, **Cancel invite**, **New key**, **Stop accepting calls**), so acting on someone no longer means typing their name. The only text boxes are **Invite someone** and **Add an agent**; adding an existing agent name is refused instead of silently replacing its key, and removing or replacing asks for confirmation. The account pages call an upload credential an agent's *upload key*.
- Clicking or dragging on the replay waveform scrolls the open tab to that moment and highlights it: the transcript message, the most specific trace step running then, or the last log before it. Clicking a row already moved the playhead; this is the reverse.
- Finchvox now has its own accounts, with the same permission checks on a laptop and on a team server. The first start prints a one-time code to create the first admin; teammates join with invite links, and the operator recovers accounts without email. Browser replay, the timing API and CLI, uploads, and operator maintenance use separate permissions. See [Server and UI settings](docs-site/src/content/docs/reference/settings.md).
- One upload address for every framework, under `/ingest` on the main port. Each deployment gets its own upload credential from **Settings → Team**, which shows ready-to-copy settings. Calls from two deployments stay separate even when they send the same trace or job ID. See [Connect an agent](docs-site/src/content/docs/start/connect.md).
- LiveKit agents need no Finchvox code and no relay: set `LIVEKIT_OBSERVABILITY_URL=<finchvox>/ingest/livekit/<upload credential>`. Finchvox takes the credential out of the address before routing and logging.
- Any framework that exports OpenTelemetry can send traces, logs, and metrics to `<finchvox>/ingest/otlp` with the standard `OTEL_EXPORTER_OTLP_*` settings.
- `finchvox.pipecat` and `finchvox.livekit` check the upload credential at startup and log whether Finchvox accepts it.
- Pipecat audio is sent in numbered parts during the call, so a crash keeps what was already sent. When the pipeline ends, Finchvox finishes the recording right away instead of waiting for the idle timer.
- `/openapi.json` is available to signed-in users, and the Sessions page links to it again.
- First run is shorter. `finchvox start` prints a setup link with the code filled in, and opens it when Finchvox runs on this computer's desktop (not in a container, over SSH, or without a terminal). Creating the first admin or accepting an invite signs you in. The admin then lands on **Connect your first agent**, which creates an upload credential with one click, shows the LiveKit setting first, and turns "Waiting for your first call" into a link when a call arrives.
- Account pages (sign-in, setup, invites, Team, timing access, and CLI approval) use the same header, layout, and buttons as the rest of Finchvox, with copy buttons for links and credentials.
- Search saved LiveKit sessions, reply timings, and spans across a time window with the [local analysis API or CLI](docs-site/src/content/docs/reference/analysis.md). Results include counts and exact replay links where evidence exists.
- Read a saved span through `/api/v1/sessions/{session_id}/spans` or its detail route, which also returns the child timings for an agent turn. Use `finchvox catalog`, `finchvox query`, `finchvox spans`, and `finchvox span` from either CLI entry point.

### Changed

- **Breaking:** sign-in is always required; there is no login-free mode. `finchvox start` still binds to `127.0.0.1` over plain HTTP. Binding to any other address requires `access.origin`, and network access requires HTTPS. A data directory keeps its accounts when you switch between the two.
- **Breaking:** the `shared` settings section is now `access` (`access.origin`, `access.tls_certificate`, `access.tls_private_key`, `access.audit_max_mb`; environment variables `FINCHVOX_ACCESS__*`), and `finchvox shared …` is now `finchvox accounts …`. An old `shared:` key or `FINCHVOX_SHARED__*` variable fails at startup and names its replacement. The `/api/access` response no longer has a `shared` field, and the sessions list no longer includes the server's `data_dir` (operators still see it in Settings).
- A second server lifespan on the same `UnifiedServer` now fails at startup with a clear error instead of breaking the first one at shutdown.
- Browser sign-in lasts 30 days instead of 24 hours. Signing out, a password reset, or removing a teammate still ends it at once.
- The LOCAL/NETWORK badge on the Sessions page and the `local` field of `/api/access` are removed.
- `finchvox start` flushes its banner, so the setup code appears in a log or process manager while the server runs.
- **Breaking:** every upload needs a deployment upload credential. Set `FINCHVOX_UPLOAD_TOKEN` (and `FINCHVOX_URL` if Finchvox is not at `http://127.0.0.1:3000`).
- **Breaking:** the Python API moved into one module per framework:

  | Before | Now |
  | --- | --- |
  | `finchvox.init(...)` | `finchvox.pipecat.init(...)` |
  | `finchvox.FinchvoxProcessor(endpoint=..., token=...)` | `finchvox.pipecat.FinchvoxProcessor()` (uses `init`'s settings) |
  | `finchvox.init_livekit(endpoint=..., http_endpoint=...)` | `finchvox.livekit.init(url=..., token=...)` |
  | `finchvox.flush_livekit()` | `finchvox.livekit.flush()` |
  | `upload_session_artifacts(trace_id, report=..., endpoint=...)` | `upload_session_artifacts(report, url=..., token=...)`; Finchvox matches the report to its call by LiveKit job ID and returns nothing |
  | `finalize_session(ctx)` returned a trace ID | returns `True` or `False` |

- **Breaking:** the health check moved from `/collector/health` to `/health`.
- Python traces and logs use OTLP over HTTP (`opentelemetry-exporter-otlp-proto-http`) instead of gRPC.
- `finchvox login` and `logout` need the new `cli` extra (`finchvox[cli]`), which installs `keyring` for the OS credential store. The server and its container image no longer include it, which cut the image from 272 MB to 255 MB. Scripts can keep using `FINCHVOX_TIMING_TOKEN` without the extra.
- An oversized report in a LiveKit session-end upload is refused with `413`, like every other size limit.
- Configure Finchvox with optional YAML and environment overrides. Use `finchvox config validate` and `finchvox config show` to check settings before startup. See the [configuration reference](docs-site/src/content/docs/reference/settings.md#configuration-reference).
- Finished recordings can now live in S3-compatible object storage. Configure `recording_store` in YAML or the equivalent environment variables. Local disk stays the default. See [where recordings are stored](docs-site/src/content/docs/reference/settings.md#where-recordings-are-stored).
- Session deletion now reports when the call is hidden but [recording cleanup is still pending](docs-site/src/content/docs/reference/data-and-privacy.md#move-or-remove-a-session).
- `finchvox start` honors its shutdown deadline even during blocked recording cleanup. Unfinished cleanup is retried on startup.
- Finchvox now saves call evidence and search tables in one local DuckDB file. Recording bytes stay outside DuckDB, on disk or in the configured object store. Use a [clean data directory](docs-site/src/content/docs/reference/data-and-privacy.md#start-with-a-clean-data-directory) when switching from an earlier development build.
- Python report uploads match by unique LiveKit job ID. A room alone does not identify a call.
- Updated the locked FastAPI version from 0.165.0 to 0.166.0.
- Updated the locked LiveKit Agents SDK to 1.9.1 and its LiveKit API and Protocol dependencies to 2.0.1.
- The slow-reply and tool-error recipes are in the **Analysis API and CLI** reference. The former guide links redirect to the slow-reply recipe, and **Troubleshooting** explains how to check missing analysis results.
- The analysis catalog shows how to answer slow-reply and tool-error questions from one page when the window is small.
- The quickstart puts both server install options on one page and ends at the first replay. The docs clarify when LiveKit Cloud redaction applies and what the separate Finchvox report hook can still collect.
- The docs homepage shows clickable previews of Sessions, Transcript, and Trace using the same screenshots as the README.

### Removed

- The OTLP/gRPC listener on port 4317, `server.grpc_port`, `--grpc-port`, `collector.max_workers`, and `FINCHVOX_GRPC_PORT` in `compose.yaml`. A config that still sets `grpc_port` fails at startup with a message explaining the change. Everything now arrives on the main port, protected by the same TLS settings and permission checks.
- The `/collector/*` upload routes and the bare `/observability/*` routes. Use the `/ingest` routes instead.
- The interactive `/docs` and `/redoc` pages, which load their assets from a CDN. Use `/openapi.json`.
- `finchvox.livekit.current_trace_id`.

### Fixed

- A LiveKit transcript message whose words were said more than once in the call, such as the start of a phone number repeated in two attempts, now links to its trace step. Before, every repeat lost its link.
- Reply timings say when some replies weren't measured, and estimate them. LiveKit doesn't time a reply that restarted because the caller kept talking, so those slow replies were missing from the chart without notice. The card now says, for example, "LiveKit timed 13 of the 17 replies the caller heard in full" and plots the missing ones as hollow points, estimated from LiveKit's caller-stop and agent-start times and kept out of the p95. `/metrics` adds `user_bot_latency.reply_count`, `timed_reply_count` and `estimated_data_points`.
- The LiveKit transcript shows the agent turns LiveKit's history leaves out: drafts dropped before they played (**draft, not played**) and replies cut off after starting (**cut off**), told apart by `lk.playout.position`. Dropped drafts don't get a label on the waveform. **Metrics → Turns** counts caller turns, spoken agent turns, cut-off replies, dropped drafts, and agent turns with no speech; `/metrics` returns them as `turn_counts`, and `/conversation` marks each LiveKit agent message with `turn_status`.
- Timing labels no longer suggest that the transcript wait and end of turn add up. End of turn already includes the wait for the final transcript. On LiveKit sessions the STT chart is titled **Wait for final transcript**, not TTFB. A transcript wait of exactly 0 reads **0 ms (ready before stop)**, because LiveKit rounds a final transcript that arrived early up to 0. The **Sessions** column is now **Caller + agent turns**, because it was never a reply count. Transcript confidence is labelled as reported by the speech provider and is hidden at 100%, which some providers report for every transcript.
- A speech request with no recorded text says **Text not recorded** in the inspector instead of showing nothing.
- The session page's **Download** and `/api/sessions/{id}/raw` return the spans as stored. Opening a call used to add Finchvox's own computed `_normalized` field to each span first, so downloaded ZIPs and the raw view carried derived values from that Finchvox version.
- The analysis API and CLI no longer hide replies LiveKit didn't time. LiveKit leaves out the timing for a reply that restarted because the caller kept talking, often the slowest reply, so a slow call could pass a `max_reply_latency_ms` filter. Sessions now report `heard_reply_count`, `timed_reply_count`, `estimated_reply_count` and `max_estimated_reply_latency_ms` (with its span and trace link), using the same caller-stop-to-agent-start estimate as the replay chart. `measured_reply_count`, `max_reply_latency_ms` and `reply_timing_source` are unchanged and still count measurements only. `replies` gains rows with `source: "estimate"`; filter `source` `ne` `estimate` for measurements only. A report that arrives after the call's timed spans now updates the index. A data directory from an earlier 0.0.19 development build needs a clean start: export its calls as ZIPs with that build first and import them afterwards.
- The LiveKit transcript shows a caller turn that LiveKit transcribed but left out of its chat history, marked **not in chat history**. For example, LiveKit drops speech that arrives while a reply can't be interrupted, if the session discards that audio, and the agent's model never receives those words. Finchvox adds such a turn only when every other caller message matches the trace. `/conversation` marks it `turn_status: "not_in_history"`.
- Starting Finchvox while it is already running no longer prints a Python traceback. It says whether the data folder or the port is taken, which process holds it and at what address, and how to stop it or run a second Finchvox on its own folder and port. It stops before the banner, so a server that cannot listen never prints a setup code. `finchvox accounts` explains the same way that it needs Finchvox stopped.
- The Sessions list reports the audio size of deployment-scoped Pipecat calls whose parts have not been compressed yet.
- An uploader address that does not exist now answers `404` instead of `403`.
- With LiveKit Agents 1.9, each call no longer leaves an empty session after it in the Sessions list. The SDK records the job shutdown in a separate trace; Finchvox now shows its steps (job shutdown, final upload, room disconnect) and logs at the end of the call's own replay, and an address saved for that trace opens the call. A downloaded ZIP still holds the conversation trace only.

- A slow upload keeps the playback start saved when it began writing the recording. Retrying an earlier redirected upload no longer replaces a report from a ZIP import, and case-distinct imported traces no longer share recording files.
- LiveKit job metadata can attach an earlier unclassified trace to its call without changing the replay URL. Transient database I/O errors no longer stop redirected recording attachment.
- Finchvox checks the complete database layout at startup, and deletion can report pending cleanup while the recording store is still busy.
- Rejected spans cannot change LiveKit job matching. A malformed redirected recording report is rejected without stopping attachment for other calls.
- Recordings uploaded ahead of a trace stay unavailable in replay until the trace is published.
- Replay uses a log's observed time when the event time is absent, including when the request limits the number of logs.
- Missing or invalid LiveKit end-to-end reply timings no longer suppress usable session-report measurements. A real zero remains a measurement.
- Replay and analysis use the same span timing rules. Cross-service queries attribute a span to the service that emitted it.
- A ZIP with malformed trace data is rejected without replacing the previously saved session.
- Replay keeps untimed replies in its statistics without plotting them at epoch zero. Legacy reply spans can receive exact citations, and the final trace update refreshes the replay timeline before polling stops.
- Opening a second trace link for the same saved session selects the newly cited step.

## [0.0.18] - 2026-12-07 — LiveKit local insights fork

This release merges the LiveKit insights fork into `main`, on top of upstream 0.0.14–0.0.17 (listed below). From those releases it keeps sessions-list pagination, resizable inspectors and the log message formatter, rebuilt for this UI. It leaves out:

- the Pipecat compatibility layer for versions before 0.0.103, because this fork requires Pipecat 1.14+;
- the Python 3.11 minimum, because this fork requires 3.12+;
- the barista e2e examples, which depend on a local Pipecat checkout;
- the inspector's Pipecat "text aggregation" and "user turn" times and `function_call` span styling, because Pipecat 1.14 does not emit `turn.text_aggregation_seconds`, `turn.user_turn_seconds` or `function_call` spans.

### Added

- The Sessions page links to the machine-readable API reference. The session list, metrics, and trace entries explain their timing units, missing values, and links to recorded steps.
- The local API can return timings and direct trace links for one saved LiveKit agent turn and its model, speech, and tool steps without returning conversation content.
- The docs site publishes an `llms.txt` index so automated clients can find the public guides.
- Static Finchvox documentation for GitHub Pages, with a guided quickstart, LiveKit and Docker examples, and a synthetic replay walkthrough.
- The docs landing page uses the original Finchvox bird, a blue-slate palette, and a real replay screenshot from a synthetic call. Its single **Start here** button links to the quickstart.
- A GitHub Actions workflow for publishing tested Linux amd64 and arm64 Finchvox images to GitHub Container Registry.
- The sessions list shows 50 sessions per page, with Previous and Next buttons and the range shown in its caption. The Sessions, LiveKit and Errors counts at the top still cover every session. `GET /api/sessions` takes `?page=` and returns the page details and `totals`.
- Delete a saved session, including its recording, transcript, traces and logs, from the session page after confirming.
- The span and log inspectors can be resized by dragging their left edge, or with the arrow keys on it, between 320 and 900 px. The width is remembered with the other display preferences.
- Log messages are formatted for reading. In the log inspector, Python dictionaries and lists are laid out over several lines and escaped `\n` sequences become line breaks. The log table shows a one-line preview, and search matches the decoded text.

- Local-first LiveKit Agents OpenTelemetry integration with optional correlated OTLP logs.
- LiveKit `SessionReport` ingestion, report-to-trace correlation, and finalized recording upload.
- LiveKit-style synchronized session replay UI with Transcript, Trace, Logs, Metrics, Environment, error markers, and inspectors.
- Support for the telemetry LiveKit Agents 1.8.9+ writes, including `lk.pii.*` content attributes.
- LiveKit voice latency normalization for E2E, transcription/end-of-turn delays, LLM TTFT, TTS TTFB, and queue wait where available.
- A [LiveKit setup guide](docs-site/src/content/docs/start/overview.md) and a runnable `examples/livekit/agent.py`.
- `--max-upload-mb` to configure the session upload limit (default 1024 MB). Unzipped size limits scale with it.
- `finchvox.livekit.on_session_end`, so connecting a LiveKit agent takes two lines: `init_livekit()` and `@server.rtc_session(on_session_end=on_session_end)`. It flushes, uploads the session report and recording, and never raises during the job's shutdown. `finalize_session(ctx)` does the same from an agent's own callback. `flush_livekit()` no longer needs the provider passed in.
- A no-code LiveKit hookup: with `LIVEKIT_OBSERVABILITY_URL=http://localhost:3000` in the agent's `.env`, the SDK sends the traces, logs, metrics, transcript and recording it normally uploads to LiveKit Cloud to Finchvox instead. Finchvox accepts OpenTelemetry over HTTP for this, matches the recording to its trace by job ID, ignores LiveKit's upload token, and does not store metrics yet. `init_livekit()` warns when both hookups are active. See [LiveKit capture and uploads](docs-site/src/content/docs/reference/livekit-capture.md).
- A `Dockerfile` and `compose.yaml` for the Finchvox server, publishing its ports on this machine only and keeping sessions in a named volume. See [Docker Compose and networking](docs-site/src/content/docs/examples/docker.md).
- LiveKit spans from Agents 1.8: `eou_detection`, `event_loop_blocked`, the LLM/TTS fallback and stream adapters, `amd`, and `wait_for_audio_track`. Lifecycle spans (`job_entrypoint`, `on_enter`, `session_close`, `rpc_call` and others) are hidden from the timeline unless they fail.
- The Metrics tab shows blocked moments of the agent's event loop, job dispatch latency, and per-model usage from the `SessionReport`.
- The Environment tab now works for LiveKit agents started with `init_livekit()`.
- A **Settings** page (gear icon in both headers, or `/settings`). Display preferences are saved in the browser and apply at once, including in other open tabs:
  - theme: **Insights** (the current look) or **Classic** (the original Finchvox colours: orange, pink, purple and green spans, amber highlights);
  - text size (small, default, large), applied to all text including charts;
  - 12- or 24-hour time;
  - the tab sessions open on, whether the Trace tab starts with all spans shown, which log levels show at first, and the "slow reply" threshold (default 2 s).

  It also shows the server's startup settings (version, data folder, ports, upload limit) read-only, from `GET /api/settings/server`. They stay command-line settings because Finchvox has no login.

### Changed

- The documentation site is now the main home for LiveKit and Docker user guides, including upload and recording details, Compose settings, backups, and Windows troubleshooting. The repository keeps contributor and release guides and links from the old guide paths.
- The quick start recommends the environment-variable hookup for room calls and documents the tested Python hookup for terminal mic replay without a LiveKit room server. The Python integration also supports sending a second copy to LiveKit Cloud.

- FastAPI 0.165 now enforces the existing per-route HTTP upload limits directly. File and archive checks are unchanged.
- Finchvox uses plain Uvicorn by default, both locally and in Docker. Docker no longer needs to exclude Uvicorn's optional packages during the build.
- The server listens on `127.0.0.1` by default instead of `0.0.0.0`, so other machines cannot reach it unless you pass `--host 0.0.0.0`. The Docker image passes it and publishes its ports on this machine only.
- `import finchvox` no longer loads the Pipecat runtime; `FinchvoxProcessor` is imported on first use.
- UI assets are local; session pages no longer require the Tailwind Play CDN.
- Pipecat runtime packages moved to the optional `pipecat` extra so LiveKit-only installs stay smaller.
- Pipecat support is now maintenance-only: existing workflows are kept working, with no new Pipecat-only features.
- Larger text throughout the UI (most small labels go from 9–11 px to 11–13 px; body text from 13 to 15 px).
- Every theme colour and font size in the UI comes from CSS variables in `ui/css/app.css`, so themes and text size are one set of values each. The Insights look was checked to be unchanged element by element.
- The Metrics charts follow the theme; in Insights they now use the Insights colours instead of the original orange, pink, purple and green.
- UI files are served with `Cache-Control: no-cache`, so the browser checks for a newer version each time (a cheap "not modified" reply when nothing changed) and a Finchvox upgrade shows at once instead of mixing old and new files.
- Icons are now line icons from a local `ui/images/icons.svg` instead of text symbols (↶ ▶ ↓ × › ⌘ ↔ ⚙), including user and agent avatars in the transcript.
- The UI adapts to narrow windows: sessions become cards below 1140 px, the inspector covers the page instead of squeezing it below 1100 px, and on phones the header shortens, the trace scrolls within its own area and the log table drops the logger column. Waveform time labels thin out to fit the width.
- The `livekit` extra installs only `livekit-agents`. The Silero, OpenAI, Deepgram and Cartesia plugin packages were not used; Agents ships its own VAD and LiveKit Inference.
- The LiveKit example uses `google/gemma-4-31b-it` instead of the deprecated `openai/gpt-4o-mini`, and no longer loads Silero by hand.
- The LiveKit adapter no longer reads attribute names used before Agents 1.8, and no longer lists span names the SDK does not create (`stt_node`, `stt_request`, `execute_tool`, `room_io`).

### Fixed

- The docs site builds a single custom 404 page with a link back to Finchvox Docs.

- LiveKit's Finchvox telemetry exporters use a short send deadline and no longer feed export errors back into the same collector during an outage.

- The LiveKit Python uploader stops waiting for an unresponsive collector instead of letting the default HTTP timeout delay session shutdown.
- Replay distinguishes a redirected recording still waiting to attach from one that is unavailable. A Pipecat chunk arriving during or after compression is kept for the next pass.
- A replacement LiveKit report no longer changes the existing recording's playback start when the replacement audio upload fails.
- Session imports coordinate publication with incoming collector writes so a trace append cannot recreate the session folder mid-replacement.
- Documented how to find a measured reply and its trace step through the local API, clarified API access, and corrected the combined text limit for session imports.
- A LiveKit Python upload with a job ID attaches only to a unique matching job, even if an older call shares the room. The redirected upload matcher tolerates malformed saved attributes.
- Failed ZIP rollback keeps a recoverable backup. A failed cross-format recording replacement restores the previous file when possible and preserves its backup otherwise.
- Replay avoids linking report messages to unrelated trace steps by position. Linked waveform labels and transcript rows use the same message time. A damaged parent relationship no longer traps the conversation and metrics readers in a loop.
- The Logs tab shows when only part of the session is loaded and lets you load more. Keyboard navigation follows the filtered rows, and focused buttons keep their native shortcuts.
- The LiveKit Python shutdown hook sends queued telemetry off the agent's event loop and stops waiting after ten seconds per flush. Pipecat reserves audio chunk numbers before sending.
- Clarified that LiveKit Cloud redaction does not mask audio or transcripts in Finchvox replays or exported sessions.
- Replay uses the LiveKit recording's actual start time when available. Transcript seeks also prefer the start of speech over the time the message was created.
- `python -m finchvox.collector` starts the unified server instead of failing on import.

- The zero-code LiveKit receiver saves recordings before replying, then attaches them by job ID when the trace arrives. This avoids losing a short call's recording while the SDK is waiting to flush its final spans.
- When the LiveKit SDK sends a separate shutdown trace for the same job, Finchvox attaches the recording and matching logs to the call trace instead of leaving them queued.
- Ordinary LiveKit HTTP logs emitted outside an active span now appear in the matching session when LiveKit supplies a job ID. Raw OpenTelemetry metrics are reported as not stored instead of being silently acknowledged.
- OpenTelemetry uploads over HTTP and gRPC now report how many spans or logs Finchvox could not save, instead of counting them as stored.

- Pipecat transcripts show each assistant reply once. Pipecat records a reply on the LLM span and again as the spoken sentences on the TTS spans, and both were joined ("Sure. Sure."). The transcript now uses what was spoken, and the LLM text only for text-only bots.
- LiveKit latency charts count each measurement once. LLM and TTS timings repeated on the hidden `llm_node` and `tts_node` wrappers, and transcription and end-of-turn delays copied onto the answering `agent_turn`, are no longer counted again.
- LiveKit's placeholders are no longer charted as timings: `-1` for an LLM request with no first token, and `0` on a user turn LiveKit could not time (such as the one it closes after the call ends).
- The Trace tab's span tree leaves out spans the timeline hides, such as `job_entrypoint` and `llm_node`, and moves their children up a level. **Show all spans** lists them again.
- Rebuilding the Docker image picks up changed code and UI files. uv reused its cached build of Finchvox until `pyproject.toml` changed, so a rebuild could serve old files.
- Slow agent turns in the Trace tab no longer show raw icon markup in their subtitle ("Response 3.4s · slow"), and spans without children no longer show an expand arrow.
- Links to a span (`/sessions/<id>#trace?span=<span id>`, which the page writes to the address bar when you select a span) open the Trace tab with that span selected. They used to open the Transcript tab with nothing selected.
- Session zip uploads can no longer delete the data folder or other sessions through unsafe paths, and must keep every file inside the session's own folder.
- A failed session upload no longer loses the existing copy of that session.
- Session uploads are limited in size and are no longer read fully into memory.
- Span writes no longer re-read the whole trace file, so they stay fast as a session grows.
- Session uploads are refused if the trace would not load, and the existing copy is kept.
- A damaged session now returns an explanation instead of a bare server error, with details in the server log.
- Oversized audio uploads are refused as they arrive instead of being stored first.
- SessionReport and environment uploads are limited to 64 MB instead of being read into memory without a limit.
- Playing audio with a corrupt chunk no longer leaves a temp file behind, and returns an explanation.
- Playback no longer serves a truncated recording while ffmpeg is still compressing it, and a crash during compression no longer leaves a partial `audio.opus` treated as final.
- Session downloads are built in a temp file instead of in memory, store already-compressed audio without compressing it again, and leave out uploads or compressions still in progress.
- Uploading a recording replaces the previous one only once the new copy is complete, keeps one recording per session, and returns `409` instead of failing if the current recording is being played. Playback, session size and audio status now agree on which recording is used.
- `upload_session_artifacts` retries a recording upload for about 31 seconds when Finchvox answers `409` because the current recording is in use.
- Error logs now include tracebacks, and logging an error containing `{` no longer raises `KeyError`.

### Removed

- Removed anonymous product usage reporting, its Cloudflare Worker, and the `finchvox start --telemetry` flag. If a launch command passes that flag, remove it. Agent traces, logs, and recording uploads are unchanged.

## [0.0.17] - 2026-4-10

- Add function call span styling and detail panel support in trace UI.
- Display user turn duration (`user_turn_seconds`) on turn spans in trace UI.
- Add text aggregation display and fix missing user-bot latency.
- Bump minimum Python version from 3.10 to 3.11.
- Add e2e bot conversation example for OTEL instrumentation.

## [0.0.16] - 2026-3-25

- Simplify object literal parsing in log message formatter.
- Beautify inspect log message rendering.

## [0.0.15] - 2026-3-12

- Add pagination to sessions list.
- Make trace and logs panels resizable.

## [0.0.14] - 2026-2-17

- Add backwards compatibility for Pipecat tracing API changes. Supports both the new per-pipeline `TracingContext` (>= 0.0.103) and the legacy singleton providers.

## [0.0.13] - 2026-2-12

- Add audio compression with automatic scheduling. WAV chunks are converted to Opus format using ffmpeg, with automatic background compression for inactive sessions.

## [0.0.12] - 2026-2-4

- Fix Error processing frame: 'AudioBufferProcessor' object has no attribute '\_last_user_frame_at' from pipecat-ai v0.0.101.

## [0.0.11] - 2026-2-3

- Add session environment information (OS, Python version, Python packages).

## [0.0.10] - 2026-2-2

- Add session download and upload for sharing sessions between machines.

## [0.0.9] - 2026-1-30

- Add error visibility improvements: error icons on spans with exceptions and ability to jump from log entries to their associated span.
- Add tool call visibility: tool icons on LLM spans and tool call names shown in the detail panel.
- Improve trace view readability with larger bars and fonts, better spacing between spans, and improved label overlap detection.

## [0.0.8] - 2026-1-27

- Add anonymous telemetry collection (can be disabled)

## [0.0.7] - 2026-1-25

- Add metrics view to session detail with a breakdown of TTFB by service (LLM, SST, TTS).

## [0.0.6] - 2026-1-20

- Show conversation STT / TTS messages prior to turn completion.
- By default, include modules from the project directory in log capture.
- Cap Pipecat's audio recorder silence insertion to 60 seconds max to prevent large audio file generation.

## [0.0.5] - 2026-1-19

- Add conversation section to session detail view to see a transcript of user <-> agent interactions.
- Add logs to raw data view.

## [0.0.4] - 2026-1-18

- Renames traces to sessions and make logs the default view

## [0.0.3] - 2-26-1-16

- Add log collection support for the standard logger and Loguru.
- Convert the trace view to a swimlane-style vs waterfall to make it easier to see how each service performs throughout the session.

## [0.0.2] - 2026-1-7

- Streamlined installation process with `finchvox.init()` and `FinchvoxProcessor`.

## [0.0.1] - 2026-1-4

Initial public release.
