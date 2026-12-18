---
title: Troubleshooting
description: Diagnose a server that won't start, missing sessions, audio, transcripts, analysis results, and duplicate spans.
---

## Finchvox won't start because it's already running

`finchvox start` stops before printing its banner, and before any setup code, if something else holds what it needs. It tells you which case it is:

```text
Finchvox is already running with this data folder.
  Folder:  D:\projects\finchvox\.finchvox-data
  Process: 23404
  Open:    http://127.0.0.1:3000

Stop it with Ctrl+C in the terminal where it runs, or run: Stop-Process -Id 23404
To run a second Finchvox at the same time, give it its own --data-dir and --port.
```

- **Already running with this data folder:** only one Finchvox can open a data folder's database at a time. Use the running one at the address shown, or stop it first. The `finchvox accounts` and `finchvox sessions` commands need it stopped too.
- **Another Finchvox is already running at… with a different data folder,** or **Port 3000 is already in use by another program:** the folder is free but the port isn't. Stop whatever holds the port, or start on another one, for example `finchvox start --port 3001`. Agents send calls to an address that includes the port, so update their upload address too.

Two Finchvox servers can run side by side when each has its own data folder and port, for example `finchvox start --data-dir D:\demo-data --port 3001`. They share nothing: separate calls, accounts and agent keys. While it runs, Finchvox keeps its process ID and address in `running.json` in its data folder, so a second start can point to it. The file is removed when Finchvox stops.

## A different app opens on port 3000

The [health endpoint](http://127.0.0.1:3000/health) should return `"service":"finchvox"`. Docker publishes `127.0.0.1` (IPv4) by default, so if another app is answering `localhost` over IPv6, open `127.0.0.1` explicitly. If the host port is already in use, [change the Compose port](../../examples/docker/#compose-settings) or run a local Finchvox install with `finchvox start --port 3100`. Point the agent at the new port too.

## No session appears

1. Open [the health endpoint](http://127.0.0.1:3000/health) from the machine running Finchvox. Look for `finchvox` in the response.
2. Check the address from the **agent's** environment too. [Docker networking](../../examples/docker/#connect-your-agent) changes what `127.0.0.1` means, and Finchvox answers `400` ("Use the configured origin") when the scheme or host differs from its origin.
3. Check the upload credential. A `401` ("Upload credential required") means the token is missing, wrong, or revoked. [Issue a new one](../../start/connect/#create-the-first-admin-and-a-key). The Python integration logs whether Finchvox accepted its credential at startup.
4. For [redirected uploads](../../start/connect/), restart the agent after setting the environment variable. Check that recording and traces are enabled. For [Python hooks](../python-integration/), call `finchvox.livekit.init()` before the session and confirm the session-end callback runs.
5. Sign in to the Finchvox browser. A signed-out browser sees only the sign-in page.
6. Look at what Finchvox received. The terminal shows each upload request and its status, and the same lines are kept for 24 hours in `<data-dir>/logs/finchvox.log` (see [the server log file](../../reference/settings/#the-server-log-file)). A `401` there means the key is wrong; no line at all means the agent never reached Finchvox.

## The trace appears, but there's no playback

Audio is a separate file. End the call cleanly so recording can finish, then check recording settings. In the terminal, use `lk agent console --record`. If you're redirecting the SDK's terminal uploads, enable `record=True` as well.

For redirected room uploads, keep traces enabled. Finchvox matches a recording to a call trace by LiveKit job ID. If it receives the recording first, it queues it until a matching trace arrives; when the match is ambiguous, it won't guess.

## The transcript, logs, or timings are missing

- **Transcript or tool content:** with the Python exporter, `allow_pii=False` omits conversation content from spans. With redirected uploads, check whether transcript recording is enabled. The SDK can remove sensitive fields from traces, but [LiveKit Cloud does not redact audio or transcripts sent to Finchvox](../../reference/livekit-capture/#choose-what-livekit-uploads).
- **Logs:** check `capture_logs` if using Python hooks and emit through Python's `logging`. Logs without a usable trace or LiveKit job identifier may not be assignable to a call. Replay sorts each log by event time, using the time it was observed if the event time is missing.
- **Timings:** Finchvox shows the data the SDK actually emits. A model that handles speech in real time can expose different timing fields than separate speech, language, and voice models.

## Replay works, but analysis results are missing

Search results are saved when traces and reports are published. Check that the query window covers the [start of the call](../../reference/analysis/#how-to-read-results): every dataset selects rows by when their call started. The analysis catalog (`finchvox catalog`) counts traces, turns and spans with no timestamp. A call whose traces have no start time cannot match a time window.

Keep `finchvox.duckdb`: it contains the saved calls as well as the search tables.

## Every span appears twice

Check whether both `LIVEKIT_OBSERVABILITY_URL` and `finchvox.livekit.init()` are active. Pick one [integration](../../start/connect/#send-your-first-call), restart the agent, and make a fresh test call.

## The Python report never attaches

The report upload (`POST /ingest/v1/livekit/session-report`) returns `202` as soon as Finchvox has saved it; it waits until the job's traces arrive. It must carry a LiveKit job ID (`400` otherwise). An earlier call in the same room does not count, and a report from a different deployment never attaches. The built-in session-end hook flushes queued traces before uploading. If you send reports yourself, call `finchvox.livekit.flush()` first. If the report still has not attached after the traces arrive, check that the traces came from the same deployment credential.

See [how recordings match calls](../../reference/livekit-capture/#how-recordings-match-calls) for the pending queue, limits and expiry.
