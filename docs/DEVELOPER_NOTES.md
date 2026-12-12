# Developer Notes

Engineering findings worth keeping across changes. Use the [docs site](../docs-site/) for user guidance and [Architecture](ARCHITECTURE.md) for how Finchvox works today. A dated observation is evidence from that run, not a guarantee about other versions or deployments.

## Deferred features

These are possible later additions, not approved work. The first shared deployment was scoped to one human group and one upload-only agent identity.

### Roles

Finchvox has no built-in roles. The proposed first shared deployment uses one internal group with the same read access. Add separate analyst and staff permissions when a workflow needs them. A replay link is a citation, not a permission.

### Time-based retention

Deletion is manual today: no timer removes old calls. A retention rule, such as a fixed period for audio or traces, can be added later once an owner decides the period and its scope. Test any such rule against saved evidence, analysis rows, downloads, and backups together, not just the live archive.

## Analyst access and evidence

**Measure discovery and evidence together.** Give each fresh analyst only a loopback connection, a time window, and one question with a known synthetic answer. Exclude shell, file, full-trace, payload, and write access from the trial. Record calls including discovery, denials, repeats, response bytes, elapsed time, and any custom parsing. Have someone open the cited span separately in the browser. Include an unmeasured session, a true zero, and a failed tool step followed by a retry.

A pre-analysis baseline (`ddb6850`) found one slow session out of two measured, with one missing. It took seven reads, including one denied full-trace request. A later unpublished prototype used catalog examples to show when a single page was enough. It answered slow replies, failed tools, and service comparisons in three, two, and two tool calls respectively, including discovery. Its slow reply was 3,520 ms with 3,200 ms to first model output. Chrome opened the cited spans, including successive links in the same tab. The prototype's assistant adapter was removed. The supported interfaces are the [local HTTP API and CLI](../docs-site/src/content/docs/reference/analysis.md).

**A small response reduces disclosure for that request, not permissions.** The local app serves sensitive reads, archive management, and ingestion. The first shared deployment calls for one human group, timing-only credentials for HTTP/CLI analysis, and a separate upload-only credential. An allowlist must distinguish the read-only `POST /api/v1/query` from upload routes; the older `/api/sessions` list also exposes the server's `data_dir`. Keep raw ports private: the gRPC listener is unencrypted and redirected uploads do not validate LiveKit's authorization header. Treat text from transcripts, logs, and tool results as evidence, not instructions for the analyst.

**Timing and attribution are different.** The selected-turn read follows recorded parent IDs, not overlapping timestamps. It reports up to 50 model, speech, and tool steps plus the full count. Timings are SDK measurements, not measurements of audible latency. Report-only tool events have generated IDs and aren't timed trace steps. Transcript-to-trace links are useful for navigation, but even a unique speaker/text match is different from a recorded parent relationship.

**Test archive replacement against an already-populated index.** An import can succeed even when some fields cannot be projected into analysis. For example, importing a ZIP with a `null` span name used to leave the saved trace in place and take all analysis reads offline. The regression replaces an indexed archive with that input, checks that a healthy archive still answers queries, and restores the damaged archive without restarting. A separate case test uses the actual filesystem: two spellings can refer to one saved folder on Windows and to two different folders on Linux.

## API reference and response behavior

The [generated OpenAPI reference](http://127.0.0.1:3000/openapi.json) lists the running app's routes. An earlier audit found incomplete field schemas on several JSON reads, JSON advertised for audio, ZIP and OTLP protobuf responses, and missing collector request-body or success-status declarations. The app currently declares API version `0.1.0`, while the package is `0.0.18`; don't use the API version to identify the installed release without verifying what it represents.

When an operation becomes a supported client contract, compare its generated description with an actual request and response. The versioned catalog, query, and span routes declare response types in FastAPI. Grouping reads, ingestion, and archive management in the reference can improve discovery without changing access.

Other behavior to account for when a client needs it: log reads return the earliest `limit` entries without a date window or cursor; `/audio/status` can return `200` with no audio for a missing session while `/trace` returns `404`.

## Upload acknowledgments

- Redirected recording `202 Accepted` means Finchvox saved the upload for later matching. It does not confirm attachment or return a receipt. Once a trace identifies the job, the replay can show a pending upload or a known attachment problem; an unavailable recording alone does not tell you what the agent sent.
- Python auto-report `201 Created` includes the matched trace ID; `404` means no reliable match. A report sent with an explicit trace ID can be saved before the trace exists.
- OpenTelemetry HTTP `200 OK` can still report rejected records. Check the response's partial-success information before treating the whole batch as stored.

## LiveKit shutdown

Measure from hang-up until the SDK finishes closing the job executor. On Windows with LiveKit Agents 1.8.13, `job exiting` was logged before shutdown callbacks ran. Use the executor pool's completion event in a version-specific test harness. Check Cloud artifacts separately: the job may have stopped before the artifacts are queryable.

For a side-by-side outage check, run the same scripted call with Cloud only, with a healthy Finchvox copy, and with Finchvox ports refusing connections or accepting them without replying. Keep Cloud telemetry enabled and use the [Python integration](../docs-site/src/content/docs/guides/python-integration.md) to send a separate copy. Test HTTP alone and both HTTP and gRPC together. Check each enabled Cloud artifact (recording, transcript, logs, traces) for the expected synthetic evidence. The pilot targets were at most 10 seconds of added job closure time and all enabled Cloud artifacts available within five minutes. Set targets before repeating the check on a different deployment.

A read timeout bounded the time spent waiting for an HTTP collector that accepted uploads without answering. The gRPC fix excluded the exporter's own diagnostics from its log stream and set a one-second deadline per trace or log batch. In the Windows retest with LiveKit Agents 1.8.13, Cloud-only job closure took 2.34 seconds and healthy dual capture took 2.44 seconds. Refusing both ports added 3.65 seconds; leaving both silent added 8.21 seconds. All enabled Cloud artifacts were visible within 69 seconds across those four calls. Per-batch limits do not guarantee a whole-job deadline with a large telemetry backlog.

Inspect actual job and trace IDs before changing recording matching. In these SDK runs, `job_shutdown`, `session_close`, `session_end_upload`, and `room_disconnect` shared the call's `agent_session` trace. With the Python hook, `on_session_end` and `shutdown_callback` did too, and the Cloud and Finchvox trace IDs agreed. There was no separate cleanup trace to compete for a redirected recording. Preserve matching for valid partial traces.

In the release checks, redirected capture worked in a self-hosted LiveKit room on Agents 1.8.9 and 1.8.13. The published-image check on 1.8.13 received a stereo Opus recording, transcript, spans, and logs from a synthetic call. The Python hook was checked on a room call recorded in both Finchvox and LiveKit Cloud and on a terminal microphone call without a room. Redirected capture was not tested in a Cloud room in that run. The [terminal example](../docs-site/src/content/docs/examples/terminal-recording.md) explains what each of `--record` and `record=True` does.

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

### Small transactions and analytics in one file

**OLTP** is the workload of looking up or changing a few records, such as an upload receipt, deletion marker, or saved dashboard. [SQLite's row-oriented B-trees](https://www.sqlite.org/fileformat.html#b_tree_pages) make those lookups efficient. **OLAP** is the workload of reading a few fields across many rows, such as calculating a month's reply latency from spans. DuckDB stores columns in groups and can skip groups using their minimum and maximum values. Time-ordered data makes those summaries more useful for time-window queries. Both workloads can run in one DuckDB file: the [column layout and indexes](https://duckdb.org/docs/2.0/guides/performance/indexing) affect performance; [transactions](https://duckdb.org/docs/2.0/sql/statements/transactions) determine what commits together and what readers can see.

Keep catalog tables small and keyed. Keep telemetry largely append-only, with typed fields for common filters. Group rows into [bounded bulk inserts](https://duckdb.org/docs/2.0/data/insert) so small catalog updates get a chance to run between batches. Serialize writes that must agree, and let queries use their own connections and consistent snapshots. Cap concurrent heavy queries if they compete with capture for CPU, memory, or disk. Add indexes on large evidence tables only when replay measurements justify their cost.

For example, upload `u-42` sends 800 spans for call `c-17`. Check that the call is live, append the spans, and save the receipt in one transaction. A retry after a lost response can find the receipt without writing the spans again. If deletion commits first, publication must reject the late upload. [Separating the database files](https://duckdb.org/docs/2.0/sql/statements/attach#transactional-semantics) introduces a recovery step between those writes: save pending work durably, apply it idempotently, and distinguish queued evidence from evidence visible in replay.

The [mixed trial](#unified-duckdb-capture-trial) measured uploads, deletions, and queries. It did not measure dashboard saves or access changes. As those features arrive, test them at the expected retained data size and peak load, including checkpoints (when the database folds its write log into the database file). Record queue wait separately from commit time. Set latency and recovery budgets before the test, and verify acknowledged writes, retries, and deletions after a forced restart. Compare with SQLite + DuckDB only if the tuned one-file layout still misses a target that separating the stores could address. Use the same load and durability settings in that comparison.

### Recording storage

Local disk or an attached volume stays the default. S3-compatible storage is the first optional recording backend; mounted NFS or SMB shares are deferred because an absent mount can look like a writable local directory. DuckDB keeps the recording reference and playback start, so recordings move independently of the database.

[obstore](https://obstore.readthedocs.io/) backs both: `LocalStore` for disk and `S3Store` for S3-compatible storage behind one `RecordingStore` ([code](../src/finchvox/recording_store.py)). The store owns put, head, ranged get, list, delete and ownership markers; publication, receipts and tombstones stay in `DuckDBCapture`. One [delivery module](../src/finchvox/recording_response.py) serves both backends. The [configuration reference](../docs-site/src/content/docs/reference/settings.md#configuration-reference) lists the streaming minimum-chunk threshold and S3 timeout defaults.

Verified on Windows with synthetic audio:

- The compatibility spike passed against moto's `ThreadedMotoServer` over plain HTTP with path-style addressing: conditional create, head, range read, list, delete, and a 6 MiB multipart upload from a staged path. A local store passed the same object operations.
- The [store contract suite](../tests/test_recording_store.py) runs every case against local disk and moto: put, head, full and ranged reads, streaming, download, delete, delete by prefix, list, ownership claiming, binding reopen, refusal of a second data directory, and refusal of a changed target.
- The [delivery suite](../tests/test_recording_delivery.py) runs the same cases for both backends: `bytes=0-0`, a middle range, the last byte, open-ended and suffix ranges, a clamped end, ignored multiple ranges and malformed headers, `416` with the total size, an empty suffix and empty object, `HEAD`, and matching, stale and weak `If-Range` validators.

How the lifecycle behaves:

- `<data-dir>/recording-store.json` binds the data directory to one target (filesystem root or S3 endpoint, bucket and prefix) and holds no credentials. A different target refuses startup before recovery or serving. A filesystem store may move with the data directory during a restore when its ownership marker proves it is the same store; the binding is rewritten to the new root.
- The store carries a `.finchvox-store` ownership marker. A second data directory cannot claim it, and a bound store with no marker is refused instead of silently re-claimed.
- A short DuckDB transaction records the write before bytes go to storage. A lock for that trace coordinates publication and cleanup outside the DuckDB writer lock. The publishing transaction rechecks the tombstone and job match and saves the reference, playback start, and size together. Startup and runtime reconciliation use the write records rather than enumerating the entire store.
- Deletion hides the call first. `202` reports pending cleanup and `204` reports completion. An uncertain S3 write stays pending even after a successful delete, because a later completion can recreate the object. A synthetic HTTP test reproduced obstore retrying a dropped PUT response and returning success, so Finchvox disables implicit S3 retries and handles the uncertain result in the write record.
- The database and S3 prefix must carry the same startup marker before cleanup. The [isolated restore procedure](../docs-site/src/content/docs/reference/data-and-privacy.md#restore-s3-recordings-into-a-separate-prefix) copies the backup to a different prefix. The deletion ledger identifies its recording store so an unrelated ledger fails before changing the restored database.

**Real-provider check:** MinIO `RELEASE.2026-12-10T19-06-49Z` (`linux/amd64`), packaged by Chainguard, ran in Docker on Windows. The [runbook](DEVELOPMENT.md#run-the-recording-suites-against-a-real-s3-compatible-server) pins the image digest. All **115 tests** in the store, delivery, DuckDB LiveKit and configuration suites passed with a private, unversioned scratch bucket over loopback HTTP. This run included local baselines and real S3 tests for range delivery, ZIP round-trip, restart, deletion, late-write cleanup, and isolated restore. A separate 6 MiB staged upload produced a two-part ETag and returned the expected bytes across the 5 MiB part boundary. The test container and its scratch data were removed.

**Deletion and restore follow-up:** The four recording and configuration suites finished with **117 passed** against the same MinIO image. An older database was refused against the live prefix, and the isolated restore refused an unrelated ledger. After applying the current ledger offline, the deleted call was absent from replay, analysis, and the restored prefix; a late upload was refused, the retained recording matched the backup byte for byte, and its exact trace link worked. The newer recording in the live prefix still played. The full Python suite passed **786 tests**, with one optional Docker test skipped. Chrome displayed the cleanup notice at 390, 768, and 1280 px and hid it on the ordinary Sessions URL.

**Publication recovery and playback:** The final recording and configuration run with pinned MinIO passed **127 tests**. The full Python suite passed **796 tests**, with one optional Docker test skipped. The [process-kill checks](../tests/test_duckdb_livekit.py) stopped Finchvox after journaling, after the provider stored the bytes, after Finchvox recorded the successful write, and after the replay reference committed. Restart never exposed uncommitted audio; retry published one playable recording. On local disk and MinIO, deletion won over an in-flight replacement, and retries through both LiveKit upload paths left the ZIP replacement intact. The uncertain-write test also exercised the [offline completion procedure](../docs-site/src/content/docs/reference/data-and-privacy.md#resolve-a-pending-s3-deletion): an absent object alone left deletion pending; after the test's controlled write had finished, operator confirmation and cleanup reached `204` and stayed complete across restart.

Chrome played the same three-second synthetic fixture from both backends. The caller and agent transcript buttons sought to **0.250 s** and **1.250 s**, within **0.13 ms** of the decoded tone onsets. In a separate loopback HTTP check on Windows, both backends streamed a **128 MiB WAV** with the expected SHA-256 checksum. Time to first byte was **24.7 ms** on local disk and **16.8 ms** on MinIO. Peak resident-memory growth in the combined Finchvox and HTTP test-client process was **0.00 MiB observed** and **1.82 MiB**, respectively, sampled every 3 ms. After disconnecting a second request after its first KiB, the response iterator released in about **1 ms** on both. These single-client measurements exclude browser decoding and the MinIO process; they do not establish production limits or compare backend speed.

**Shutdown and older development stores:** Uvicorn's HTTP drain timeout does not bound application shutdown, which joins the recording workers. The CLI owns both listener signals and enforces the configured deadline on the process. A subprocess test blocks the recording cleanup worker: clean shutdown exits normally, a stalled shutdown reaches the deadline, and the next startup removes the obsolete recording using the saved write entry while keeping the current recording intact. The full suite passed **800 tests** with one optional Docker test skipped. The opt-in Docker suite rebuilt the Linux image and passed all eight tests, including a clean `docker stop` and restart with saved sessions. Startup refuses a database with an older recording schema or a reference without a corresponding write entry before claiming or cleaning the store. New recording tables are created in one transaction, so an interrupted setup cannot leave a partial schema. Move saved calls from older builds through explicit ZIP exports.

## Storage contract

**Agreed behavior for storage.** The [call-identity cases](../tests/test_call_catalog_contract.py) run against the in-memory reference and the DuckDB catalog. The broader [shared storage cases](../tests/test_storage_contract.py) still use the in-memory reference. The [current server](ARCHITECTURE.md#match-and-store-the-evidence) uses DuckDB and recording files; use the real collector and replay routes to catch publication failures that an in-memory test cannot exercise.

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

An unpublished `0.0.18` candidate built from `8b23827` plus follow-up fixes passed the [local load check](#local-analysis-performance) and was verified as a fresh wheel and a Linux `amd64` image. The wheel indexed a synthetic archive saved before the upgrade. [HTTP and CLI](../docs-site/src/content/docs/reference/analysis.md) answers agreed, and rebuilding the index kept all five saved files byte-identical.

A full scripted call in a LiveKit Cloud room produced a transcript, recording, spans, and logs in the image. Chrome played the 13.74-second recording and opened the model span cited by the analysis result: a 3.84-second reply with 3.20 seconds to first model output. Docker restart preserved the span and recording. The run checked local capture; the [separate outage check](#livekit-shutdown) measured Cloud artifact delivery. The candidate passed 646 Python tests, including Docker, LiveKit Agents 1.8.13, and Pipecat 1.14.0, plus 10 docs tests. Use the [release checks](DEVELOPMENT.md#local-analysis-release-checks) to retest a new build.

## Dependency upgrade verification

FastAPI moved from 0.165.0 to 0.166.0, and LiveKit Agents moved from 1.8.13 to 1.9.1. The SDK upgrade moved both LiveKit API and Protocol to 2.0.1. The [standard suite and Ruff](DEVELOPMENT.md#tests) passed after each upgrade (645 passed; the opt-in Docker smoke test was skipped). After the SDK upgrade, the docs build and 10 docs tests passed, as did 18 upload and recording tests on the minimum supported SDK, LiveKit Agents 1.8.9. The [local room check](#replay-and-recording-integrity) verified the upgraded SDK against a running LiveKit server. Repeat the corresponding checks when either dependency changes.

## Docker image size

**Historical baseline.** On `python:3.13-slim`, using plain Uvicorn reduced the image from 201 MB to 177 MB without changing the measured 1.2-second startup. Skipping precompiled Python bytecode took it to 165 MB and 2.0 seconds. Alpine took it to 105 MB and 1.9–2.2 seconds, with the tradeoff of a different C library and fewer compatible package builds. The optional ffmpeg build was about 625 MB. These sizes describe the test builds.

All four builds served the UI and accepted a span. Plain Uvicorn kept the Debian base and startup time. Its optional faster event loop and HTTP parser only affect HTTP traffic; they do not affect gRPC, and their impact on concurrent uploads is unmeasured.
