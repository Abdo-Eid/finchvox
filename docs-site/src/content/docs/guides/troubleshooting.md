---
title: Troubleshooting
description: Diagnose missing sessions, audio, transcripts, analysis results, and duplicate spans.
---

## A different app opens on port 3000

The [collector health endpoint](http://127.0.0.1:3000/collector/health) should return `"service":"finchvox-collector"`. Docker publishes `127.0.0.1` (IPv4) by default, so if another app is answering `localhost` over IPv6, open `127.0.0.1` explicitly. If the host port is already in use, [change the Compose port](../../examples/docker/#compose-settings) or run a local Finchvox install with `finchvox start --port 3100`. Point the agent at the new port too.

## No session appears

1. Open [the collector health endpoint](http://localhost:3000/collector/health) from the machine running Finchvox. Look for `finchvox-collector` in the response.
2. Check the address from the **agent's** environment too. [Docker networking](../../examples/docker/#connect-your-agent) changes what `localhost` means.
3. For [redirected uploads](../../start/connect/), restart the agent after setting the environment variable. Check that recording and traces are enabled. For [Python hooks](../python-integration/), call `init_livekit()` before the session and confirm the session-end callback runs.

## The trace appears, but there's no playback

Audio is a separate file. End the call cleanly so recording can finish, then check recording settings. In the terminal, use `lk agent console --record`. If you're redirecting the SDK's terminal uploads, enable `record=True` as well.

For redirected room uploads, keep traces enabled. Finchvox matches a recording to a call trace by LiveKit job ID. If it receives the recording first, it queues it until a matching trace arrives; when the match is ambiguous, it won't guess.

## The transcript, logs, or timings are missing

- **Transcript or tool content:** with the Python exporter, `allow_pii=False` omits conversation content from spans. With redirected uploads, check whether transcript recording is enabled. The SDK can remove sensitive fields from traces, but [LiveKit Cloud does not redact audio or transcripts sent to Finchvox](../../reference/livekit-capture/#choose-what-livekit-uploads).
- **Logs:** check `capture_logs` if using Python hooks and emit through Python's `logging`. Logs without a usable trace or LiveKit job identifier may not be assignable to a call.
- **Timings:** Finchvox shows the data the SDK actually emits. A model that handles speech in real time can expose different timing fields than separate speech, language, and voice models.

## Replay works, but analysis results are missing

Open [the analysis catalog](http://127.0.0.1:3000/api/v1/catalog) and check `index.ready`. A query returning `503` means the background index is not ready. If a session just arrived or its report was updated, retry after capture settles. Check that the query window covers the [timestamp used by that dataset](../../reference/analysis/#how-to-read-results).

`unreadable_sessions` counts damaged traces omitted from analysis. Replace or repair the saved archive to restore its results. `unreadable_reports` counts damaged reports whose traces are still searchable.

Finchvox rebuilds an incompatible or corrupted index at startup. To rebuild manually, stop Finchvox and remove `analysis-index.sqlite3` and any `analysis-index.sqlite3-wal`, `analysis-index.sqlite3-shm`, or `analysis-index.sqlite3-journal` files from the [data directory](../../reference/data-and-privacy/#whats-in-a-session). Keep `sessions/`, which contains the saved evidence used for replay and exports. Start Finchvox again and wait for the index to become ready.

## Every span appears twice

Check whether both `LIVEKIT_OBSERVABILITY_URL` and `init_livekit()` are active. Pick one [integration](../../start/connect/#set-the-upload-url), restart the agent, and make a fresh test call.

## The Python report upload returns 404

When the report has a LiveKit job ID, Finchvox needs a unique saved trace with that job ID. An earlier call in the same room does not count. The built-in session-end hook tries to send queued traces before uploading the report. If you send reports yourself, call `finchvox.flush_livekit()` before the upload. If a report still cannot be matched, pass the known 32-character trace ID to `upload_session_artifacts(trace_id=..., report=...)`.

For redirected SDK uploads, see [how recordings match calls](../../reference/livekit-capture/#how-recordings-match-calls) instead.
