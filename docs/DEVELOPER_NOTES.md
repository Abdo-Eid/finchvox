# Developer Notes

Engineering findings worth keeping across changes. Use the [docs site](../docs-site/) for user guidance and [Architecture](ARCHITECTURE.md) for how Finchvox works today. A dated observation is evidence from that run, not a guarantee about other versions or deployments.

## Analyst access and evidence

**A smaller response didn't make analysts read less.** In two local trials on 29 November 2026, the selected-turn response helped analysts cite more specific steps, but both still requested the full trace. Test a client with only the permitted reads and no shell or raw file access to find out whether the smaller response is sufficient. Compare with the same client unrestricted to see whether it would choose that path on its own. Score the evidence in the answer as well as attempted reads, repeated reads, and custom parsing.

**A small response reduces disclosure for that request, not permissions.** The local app serves sensitive reads, archive management, and ingestion. Separate staff, analyst, and uploader access before shared use. Keep raw ports private: the gRPC listener is unencrypted and redirected uploads do not validate LiveKit's authorization header. Treat text from transcripts, logs, and tool results as evidence, not instructions for the analyst.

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

Exercise the HTTP upload and gRPC telemetry failures separately. Before the HTTP timeout fix, a collector that accepted the request without replying delayed `job exiting` to about 302 seconds and Cloud audio and transcript missed five minutes. With only HTTP affected, adding a reply timeout brought the extra shutdown time below 6 seconds in the pilot.

When both ports refused connections, the worker originally did not report job closure within 55 seconds: OpenTelemetry retried failed sends, and the Finchvox handler sent the exporter’s own diagnostics back to the same collector. Finchvox now excludes those diagnostics from its log exporter and sets the SDK's gRPC deadline to one second per trace or log batch. In a Windows Cloud retest with LiveKit Agents 1.8.13, Cloud-only job closure took 2.34 seconds, healthy Finchvox 2.44, both ports refused 5.99, and both ports silent 10.55. Cloud recording, transcript, logs, and traces were visible within 69 seconds across all four calls. This is a short-call baseline; per-batch limits do not guarantee a whole-job deadline with a large telemetry backlog.

Inspect actual job and trace IDs before changing recording matching. In these SDK runs, `job_shutdown`, `session_close`, `session_end_upload`, and `room_disconnect` shared the call's `agent_session` trace. With the Python hook, `on_session_end` and `shutdown_callback` did too, and the Cloud and Finchvox trace IDs agreed. There was no separate cleanup trace to compete for a redirected recording. Preserve matching for valid partial traces.

## Replay and recording integrity

Treat the saved recording and its playback start as a pair. Replacing a report before its audio succeeds must not move the existing recording on the replay timeline. ZIP replacement must use the same per-session lock as collector writes; a regression test pauses publication between folder moves and checks that a waiting span is written into the replacement. Pipecat compression must retain the source chunks when the recording changes mid-run so the next pass can include late audio.

Verify call identity separately from playback. Use two jobs in the same room and deliver the second report before its trace. A Python report lookup should return `404` and succeed on retry once its trace is available. A redirected recording should wait for that trace. In both cases, confirm the earlier session's evidence stayed intact.

For seek accuracy, compare the browser player's actual seek position with speech onset in the recording, separately for caller and agent. Choose the tolerance before testing. A successful jump only verifies playback; separately check that a transcript message selects the right trace turn and that repeated or missing text doesn't link to an unrelated span.

## Replay performance

Measure archive listing, trace rendering, and audio loading separately. In a local synthetic check on 6 December 2026, the file-based listing took about 80 ms for 10 sessions, 530 ms for 50, and 2.04 s for 200 (120 spans each, median of five repository calls). Switching to a 350-row Trace view and waiting two animation frames took about 200 ms in one Chrome run. Loading and decoding a 300-second, 28.8 MB WAV took about 2.57 s (median of three loopback loads). These are local baselines, not production budgets. Use the same fixtures for comparison if the relevant path becomes a bottleneck.

## Docker image size

**Historical baseline, 7 November 2026.** On `python:3.13-slim`, using plain Uvicorn reduced the image from 201 MB to 177 MB without changing the measured 1.2-second startup. Skipping precompiled Python bytecode took it to 165 MB and 2.0 seconds. Alpine took it to 105 MB and 1.9–2.2 seconds, with the tradeoff of a different C library and fewer compatible package builds. The optional ffmpeg build was about 625 MB. These sizes describe the test builds.

All four builds served the UI and accepted a span. Plain Uvicorn kept the Debian base and startup time. Its optional faster event loop and HTTP parser only affect HTTP traffic; they do not affect gRPC, and their impact on concurrent uploads is unmeasured.
