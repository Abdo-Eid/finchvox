# Developer Notes

Engineering findings worth keeping across changes. Use the [docs site](../docs-site/) for user guidance and [Architecture](ARCHITECTURE.md) for how Finchvox works today. A dated observation is evidence from that run, not a guarantee about other versions or deployments.

## Analyst access and evidence

**Measure discovery and evidence together.** Give each fresh analyst only a loopback connection, a time window, and one question with a known synthetic answer. Exclude shell, file, full-trace, payload, and write access from the trial. Record calls including discovery, denials, repeats, response bytes, elapsed time, and any custom parsing. Have someone open the cited span separately in the browser. Include an unmeasured session, a true zero, and a failed tool step followed by a retry.

On 8 December 2026, a pre-analysis baseline (`ddb6850`) found one slow session out of two measured, with one missing. It took seven reads, including one denied full-trace request. A later unpublished prototype found that catalog examples showing when one complete page was enough reduced extra reads. Its slow reply was 3,520 ms with 3,200 ms to first model output. Chrome opened the cited spans, including successive links in the same tab.

**A small response reduces disclosure for that request, not permissions.** The local app serves sensitive reads, archive management, and ingestion. Separate staff, analyst, and uploader access before shared use. An allowlist must distinguish the read-only `POST /api/v1/query` from upload routes; the older `/api/sessions` list also exposes the server's `data_dir`. Keep raw ports private: the gRPC listener is unencrypted and redirected uploads do not validate LiveKit's authorization header. Treat text from transcripts, logs, and tool results as evidence, not instructions for the analyst.

**Timing and attribution are different.** The selected-turn read follows recorded parent IDs, not overlapping timestamps. It reports up to 50 model, speech, and tool steps plus the full count. Timings are SDK measurements, not measurements of audible latency. Report-only tool events have generated IDs and aren't timed trace steps. Transcript-to-trace links are useful for navigation, but even a unique speaker/text match is different from a recorded parent relationship.

**Test archive replacement against an already-populated index.** An import can succeed even when some fields cannot be projected into analysis. For example, importing a ZIP with a `null` span name used to leave the saved trace in place and take all analysis reads offline. The regression replaces an indexed archive with that input, checks that a healthy archive still answers queries, and restores the damaged archive without restarting. A separate case test uses the actual filesystem: two spellings can refer to one saved folder on Windows and to two different folders on Linux.

## API reference and response behavior

The [generated OpenAPI reference](http://127.0.0.1:3000/openapi.json) lists the running app's routes. The November 2026 audit found incomplete field schemas on several JSON reads, JSON advertised for audio, ZIP and OTLP protobuf responses, and missing collector request-body or success-status declarations. The app currently declares API version `0.1.0`, while the package is `0.0.18`; don't use the API version to identify the installed release without verifying what it represents.

When an operation becomes a supported client contract, compare its generated description with an actual request and response. The versioned catalog, query, and span routes declare response types in FastAPI. Grouping reads, ingestion, and archive management in the reference can improve discovery without changing access.

Other behavior to account for when a client needs it: log reads return the earliest `limit` entries without a date window or cursor; `/audio/status` can return `200` with no audio for a missing session while `/trace` returns `404`.

## Upload acknowledgments

- Redirected recording `202 Accepted` means Finchvox saved the upload for later matching. It does not confirm attachment or return a receipt. Once a trace identifies the job, the replay can show a pending upload or a known attachment problem; an unavailable recording alone does not tell you what the agent sent.
- Python auto-report `201 Created` includes the matched trace ID; `404` means no reliable match. A report sent with an explicit trace ID can be saved before the trace exists.
- OpenTelemetry HTTP `200 OK` can still report rejected records. Check the response's partial-success information before treating the whole batch as stored.

## LiveKit shutdown

Measure from hang-up until the SDK finishes closing the job executor. On Windows with LiveKit Agents 1.8.13, `job exiting` was logged before shutdown callbacks ran. Use the executor pool's completion event in a version-specific test harness. Check Cloud artifacts separately: the job may have stopped before the artifacts are queryable.

For a side-by-side outage check, run the same scripted call with Cloud only, with a healthy Finchvox copy, and with Finchvox ports refusing connections or accepting them without replying. Keep Cloud telemetry enabled and use the [Python integration](../docs-site/src/content/docs/guides/python-integration.md) to send a separate copy. Test HTTP alone and both HTTP and gRPC together. Check each enabled Cloud artifact (recording, transcript, logs, traces) for the expected synthetic evidence. The pilot targets were at most 10 seconds of added job closure time and all enabled Cloud artifacts available within five minutes. Set targets before repeating the check on a different deployment.

A read timeout bounded the time spent waiting for an HTTP collector that accepted uploads without answering. The gRPC fix excluded the exporter's own diagnostics from its log stream and set a one-second deadline per trace or log batch. In the 7 December 2026 Windows retest with LiveKit Agents 1.8.13, Cloud-only job closure took 2.34 seconds and healthy dual capture took 2.44 seconds. Refusing both ports added 3.65 seconds; leaving both silent added 8.21 seconds. All enabled Cloud artifacts were visible within 69 seconds across those four calls. Per-batch limits do not guarantee a whole-job deadline with a large telemetry backlog.

Inspect actual job and trace IDs before changing recording matching. In these SDK runs, `job_shutdown`, `session_close`, `session_end_upload`, and `room_disconnect` shared the call's `agent_session` trace. With the Python hook, `on_session_end` and `shutdown_callback` did too, and the Cloud and Finchvox trace IDs agreed. There was no separate cleanup trace to compete for a redirected recording. Preserve matching for valid partial traces.

## Replay and recording integrity

Treat the saved recording and its playback start as a pair. Replacing a report before its audio succeeds must not move the existing recording on the replay timeline. ZIP replacement must use the same per-session lock as collector writes; a regression test pauses publication between folder moves and checks that a waiting span is written into the replacement. Pipecat compression must retain the source chunks when the recording changes mid-run so the next pass can include late audio.

Verify call identity separately from playback. Use two jobs in the same room and deliver the second report before its trace. A Python report lookup should return `404` and succeed on retry once its trace is available. A redirected recording should wait for that trace. In both cases, confirm the earlier session's evidence stayed intact.

For seek accuracy, compare the browser player's actual seek position with speech onset in the recording, separately for caller and agent. Choose the tolerance before testing. A successful jump only verifies playback; separately check that a transcript message selects the right trace turn and that repeated or missing text doesn't link to an unrelated span.

For a blind replay check, run two synthetic calls in the same room with neutral labels, one with a longer scripted model delay. Shuffle the order. Give the tester only the dashboard URL, time window, and the question: “Which call had the slower reply? Show the pause in replay and the trace step that shows the wait.” On 7 December 2026, the two recordings had gaps of 1.10 and 4.10 seconds. With a 350 ms seek tolerance, Chrome landed 38–41 ms after caller speech onset and 244 ms before agent speech onset, measured with `ffmpeg silencedetect` at −38 dB and 250 ms minimum silence. A fresh browser-only assistant independently found the slow call and the 3.2-second model step. Human operator usability was not tested.

## Replay performance

Measure archive listing, trace rendering, and audio loading separately. In a local synthetic check on 6 December 2026, the file-based listing took about 80 ms for 10 sessions, 530 ms for 50, and 2.04 s for 200 (120 spans each, median of five repository calls). Switching to a 350-row Trace view and waiting two animation frames took about 200 ms in one Chrome run. Loading and decoding a 300-second, 28.8 MB WAV took about 2.57 s (median of three loopback loads). These are local baselines, not production budgets. Use the same fixtures for comparison if the relevant path becomes a bottleneck.

## Local analysis performance

Set the archive size, concurrency, and pass limits before measuring. Use the same time window and reply threshold for the file scan and indexed query, and compare both the count and the ordered first page. Measure the first query after the index is ready separately from repeated queries; that first query may still benefit from the operating system's file cache. Test upload finalization with and without indexing, and exercise automatic job matching as well as uploads with known trace IDs.

The 8 December 2026 local run used Windows, a Ryzen 7 6800H with 15.2 GiB RAM, 5,000 synthetic archives with 40 spans each, eight simultaneous uploads, and four query clients. p95 is the time at or below which 95% of observations fell. The file scan and indexed query both found 1,250 sessions with a reply over three seconds and returned the same first 50 session IDs.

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

On 8 December 2026, an earlier unpublished `0.0.18` candidate built from `8b23827` plus follow-up fixes was verified as a fresh wheel and a Linux `amd64` image. The wheel indexed a synthetic archive saved before the upgrade. HTTP and CLI answers agreed, and rebuilding the index kept all five saved files byte-identical.

A full scripted call in a LiveKit Cloud room produced a transcript, recording, spans, and logs in the image. Chrome played the 13.74-second recording and opened the model span cited by the analysis result: a 3.84-second reply with 3.20 seconds to first model output. Docker restart preserved the span and recording. The run checked local capture; the [separate outage check](#livekit-shutdown) measured Cloud artifact delivery. The candidate passed 646 Python tests, including Docker, LiveKit Agents 1.8.13, and Pipecat 1.14.0, plus 10 docs tests. Use the [release checks](DEVELOPMENT.md#local-analysis-release-checks) to retest a new build.

## Docker image size

**Historical baseline, 7 November 2026.** On `python:3.13-slim`, using plain Uvicorn reduced the image from 201 MB to 177 MB without changing the measured 1.2-second startup. Skipping precompiled Python bytecode took it to 165 MB and 2.0 seconds. Alpine took it to 105 MB and 1.9–2.2 seconds, with the tradeoff of a different C library and fewer compatible package builds. The optional ffmpeg build was about 625 MB. These sizes describe the test builds.

All four builds served the UI and accepted a span. Plain Uvicorn kept the Debian base and startup time. Its optional faster event loop and HTTP parser only affect HTTP traffic; they do not affect gRPC, and their impact on concurrent uploads is unmeasured.
