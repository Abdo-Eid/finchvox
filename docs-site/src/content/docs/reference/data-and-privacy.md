---
title: Data and privacy
description: Know what is stored locally, what may still go to LiveKit Cloud, and how to manage saved calls.
---

## What's in a session

A session can contain audio, transcripts, tool inputs and results, traces, and Python logs. Treat the data directory and any downloaded ZIP as sensitive. By default the data directory is `~/.finchvox`; Compose uses a [named volume](../../examples/docker/#back-up-or-move-sessions). The `evidence.duckdb` database holds saved telemetry and search results. Audio stays in separate files. Finchvox does not send product usage reports.

Finchvox has no built-in login or per-user permissions and binds to `127.0.0.1` by default. Keep it on your machine. Before making it reachable from another machine, put authentication and TLS (encrypted transport) in front of the dashboard, HTTP API, and any collector ports you expose.

## API access

The [analysis API and tools](../analysis/) return selected fields such as timing, tool names, service labels, and replay links. They leave out transcripts, audio, and tool inputs and results. A client that can reach the whole server can also request the full trace or use routes that import, replace, and delete sessions. A replay link opens the regular replay page, which loads the full trace.

Use test calls when trying an analyst client locally. The analysis API returns fewer fields; it does not give a client restricted access to the rest of the server. If you expose only selected reads, enforce that restriction outside Finchvox and keep direct access to the server private. A hosted model can receive data from its client even when Finchvox runs on your machine.

## What goes to LiveKit Cloud

[Redirecting SDK uploads](../../start/connect/) changes where the SDK sends observability data, not where media or models run. The [Python integration](../../guides/python-integration/) sends a separate copy to Finchvox without disabling LiveKit's own uploads.

[LiveKit Cloud redaction](https://docs.livekit.io/testing/observability/pii-redaction/#coverage) is off by default. When enabled, LiveKit attempts to remove detected personal information from recordings stored in Cloud; it does not guarantee complete removal or redact the audio and transcript copies sent to Finchvox. Treat local replays and downloaded archives as sensitive. The SDK may strip sensitive attributes from traces before export, which does not redact the audio or transcript.

Do not assume `record=True` is local-only with LiveKit Cloud. Review your LiveKit recording settings before turning it on. If you use the Python integration, `allow_pii=False` strips conversational content from exported spans but does not redact separately exported logs, reports, or recordings.

## Move or remove a session

Download a saved session from its session page. To load that zip elsewhere, use **Import session** on the destination Finchvox's **Sessions** list. An import with the same session ID replaces the saved copy; uploads already in progress can still add evidence afterward. End the call first if you want the archive to be the only evidence in the replacement. Check it for sensitive data before sharing.

Use **Delete session** on the session page. Replay and analysis hide the call together, and later uploads for the deleted trace cannot recreate it. Deletion does not remove copies in LiveKit Cloud, backups, `console-recordings/`, or exported ZIPs.

## Start with a clean data directory

If you ran an earlier development build, pass a new directory, for example `finchvox start --data-dir ./.finchvox-duckdb`. Use **Import session** to bring in a ZIP you want to keep. Starting Finchvox does not scan old session folders or upgrade trial databases.

## Back up the data directory

The database and the audio it references live under the same data directory:

```text
Finchvox data directory/
|-- evidence.duckdb   Call data and analysis
|-- recordings/       Finished audio
`-- ...               Pending and staging files
```

Stop Finchvox, then copy the entire data directory so the database and the files it references come from the same point in time. For a container, see the [Docker volume backup example](../../examples/docker/#back-up-or-move-sessions). Use a session ZIP when you only need one saved call. Keep backups and ZIPs private; both can contain call audio and transcripts.

## Restore an older backup

An older backup can contain calls deleted since it was made. Restore a copy of the backup into a separate directory and apply the latest deletion records before serving it. Keep those records separately from the older backup and check that they came from the same Finchvox store.

With Finchvox installed, use this Python example to export deletion records from the current store and apply them to a copy of an older backup. Both directories must contain their respective `evidence.duckdb` files, and neither store can be open in a running server.

```python
from pathlib import Path
from finchvox.duckdb_capture import DuckDBCapture

ledger = Path("latest-deletions.json")
current = DuckDBCapture(Path("current"))
current.write_deletion_ledger(ledger)
current.close()

restored = DuckDBCapture(Path("restored"))
restored.apply_deletion_ledger(ledger)
restored.close()
```

Check the restored copy on your machine before sharing it. For example, after restoring a backup containing `old-booking`, verify that its trace and audio both return `404` and that it is absent from analysis. Open a call you kept and confirm its recording still plays and an exact trace link opens the expected step. If you cannot recover the latest deletion records, keep the older restore offline.
