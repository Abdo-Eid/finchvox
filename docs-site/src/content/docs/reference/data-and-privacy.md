---
title: Data and privacy
description: Know what is stored locally, what may still go to LiveKit Cloud, and how to manage saved calls.
---

## What's in a session

A session can contain audio, transcripts, tool inputs and results, traces, and Python logs. Treat the data directory, recording store, and downloaded ZIPs as sensitive. By default the data directory is `~/.finchvox`; Compose uses a [named volume](../../examples/docker/#back-up-or-move-sessions). Finchvox does not send product usage reports.

Finchvox has no built-in login or per-user permissions and binds to `127.0.0.1` by default. Keep it on your machine. Before making it reachable from another machine, put authentication and TLS (encrypted transport) in front of the dashboard, HTTP API, and any collector ports you expose.

### Where call data goes

```text
Browser <-> Finchvox
              |-- DuckDB: call data, audio reference, playback start
              `-- Finished audio: local files OR S3-compatible objects
```

Finchvox looks up the saved call and streams the audio from the selected store. The browser uses Finchvox for playback with either backend. The database, pending uploads, and Pipecat audio chunks stay on disk. See [how to configure the recording store](../settings/#where-recordings-are-stored).

## API access

The [analysis API and tools](../analysis/) return selected fields such as timing, tool names, service labels, and replay links. They leave out transcripts, audio, and tool inputs and results. A client that can reach the whole server can also request the full trace or use routes that import, replace, and delete sessions. A replay link opens the regular replay page, which loads the full trace.

Use test calls when trying an analyst client locally. The analysis API returns fewer fields; it does not give a client restricted access to the rest of the server. If you expose only selected reads, enforce that restriction outside Finchvox and keep direct access to the server private. A hosted model can receive data from its client even when Finchvox runs on your machine.

## What goes to LiveKit Cloud

[Redirecting SDK uploads](../../start/connect/) changes where the SDK sends observability data, not where media or models run. The [Python integration](../../guides/python-integration/) sends a separate copy to Finchvox without disabling LiveKit's own uploads.

[LiveKit Cloud redaction](https://docs.livekit.io/testing/observability/pii-redaction/#coverage) is off by default. When enabled, LiveKit attempts to remove detected personal information from recordings stored in Cloud; it does not guarantee complete removal or redact the audio and transcript copies sent to Finchvox. Treat local replays and downloaded archives as sensitive. The SDK may strip sensitive attributes from traces before export, which does not redact the audio or transcript.

Do not assume `record=True` is local-only with LiveKit Cloud. Review your LiveKit recording settings before turning it on. If you use the Python integration, `allow_pii=False` strips conversational content from exported spans but does not redact separately exported logs, reports, or recordings.

## Move or remove a session

Download a saved session from its session page. To load that zip elsewhere, use **Import session** on the destination Finchvox's **Sessions** list. An import with the same session ID replaces the saved copy. An exact retry of an already attached redirected upload leaves the imported report and audio in place. New uploads can still add evidence, so end the call first if you want the archive to be the only evidence in the replacement. Check it for sensitive data before sharing.

Use **Delete session** on the session page. Replay and analysis hide the call together, and later uploads for the deleted trace cannot recreate it. Deletion does not remove copies in LiveKit Cloud, backups, `console-recordings/`, or exported ZIPs.

If the Sessions page says **Recording cleanup is pending**, Finchvox has hidden the session and will keep retrying cleanup while it runs. `DELETE /api/sessions/{session_id}` can return `202` promptly during a slow upload or storage operation. It returns `204` once cleanup is complete; you can repeat it for the same session. If an S3 upload lost its response, the provider might still finish writing the audio later. Finchvox keeps that cleanup pending even if the object is currently absent. Check with the storage provider before treating those bytes as permanently removed.

### Resolve a pending S3 deletion

If the provider is reachable but cleanup stays pending after a lost upload response, ask the provider administrator to confirm that no earlier PUT or multipart completion for the call can still finish. An empty listing, a successful delete, or a Finchvox restart does not establish this. Leave cleanup pending if the provider cannot confirm it.

After confirmation, stop Finchvox. Use the same configuration and credentials as the server, including any environment overrides. Run the following offline for the deleted session ID:

```python
from pathlib import Path
from finchvox.config import resolve_config
from finchvox.duckdb_capture import DuckDBCapture

config, _ = resolve_config(Path("finchvox.yaml"))
capture = DuckDBCapture(config.server.data_dir, recording_settings=config.recording_store, existing_only=True)
try:
    complete = capture.confirm_deleted_recording_writes_settled("old-booking")
    print("Cleanup complete" if complete else "Cleanup still pending")
finally:
    capture.close()
```

Finchvox rejects a session ID that has no deletion record. The operation retries storage deletion before reporting completion and does not restore replay. Restart Finchvox and repeat the `DELETE` request to verify it returns `204`.

## Start with a clean data directory

If you ran an earlier development build, pass a new directory, for example `finchvox start --data-dir ./.finchvox-duckdb`. This includes earlier DuckDB builds without the current database version and recording keys. For S3-compatible storage, choose a fresh prefix as well. Export the sessions you want to keep as ZIPs in the previous build, then use **Import session** in the new build. Finchvox does not automatically migrate earlier databases or scan old session folders.

## Back up the data directory

The database and the audio it references are backed up together:

```text
Finchvox data directory/
|-- evidence.duckdb        Call data and analysis
|-- recording-store.json   Which recording store this database owns (no secrets)
|-- recordings/            Finished audio, with local storage (the default)
`-- ...                    Pending and staging files
```

Stop Finchvox before making the backup so the database and recordings come from the same point in time. Always copy the entire data directory, including `recording-store.json`. Also copy any separately mounted local recording volume, or back up the configured S3 prefix, including the `.finchvox-store` and `.finchvox-generation` markers. A copy of the data directory alone does not include S3 audio.

For a container, see the [Docker volume backup example](../../examples/docker/#back-up-or-move-sessions). Use a session ZIP when you only need one saved call. Keep backups and ZIPs private; both can contain call audio and transcripts.

## Restore an older backup

An older backup can contain calls deleted since it was made. Restore a copy of the backup into a separate directory and apply the latest deletion records before serving it. Keep those records separately from the older backup and check that they came from the same Finchvox store.

For local disk, use this Python example to export deletion records from the current store and apply them to an older backup. Both directories must contain their existing `evidence.duckdb` and `recording-store.json` files, and neither store can be open in a running server. Use a ledger exported by the current Finchvox version; it checks that the ledger belongs to the recording store.

```python
from pathlib import Path
from finchvox.duckdb_capture import DuckDBCapture

ledger = Path("latest-deletions.json")
current = DuckDBCapture(Path("current"), existing_only=True)
try:
    current.write_deletion_ledger(ledger)
finally:
    current.close()

restored = DuckDBCapture(Path("restored"), existing_only=True)
try:
    restored.apply_deletion_ledger(ledger)
finally:
    restored.close()
```

Check the restored copy on your machine before sharing it. For example, after restoring a backup containing `old-booking`, verify that its trace and audio both return `404` and that it is absent from analysis. Open a call you kept and confirm its recording still plays and an exact trace link opens the expected step. If you cannot recover the latest deletion records, keep the older restore offline.

### Restore S3 recordings into a separate prefix

1. Copy the backed-up data directory to `restored/`. Copy the matching recording objects and both markers (`.finchvox-store` and `.finchvox-generation`) from the same backup into a new, isolated prefix, for example `finchvox-restore`. Keep the live prefix intact.
2. Prepare `current.yaml` for the current store and `restored.yaml` with the restored data directory and isolated prefix. Keep both Finchvox servers stopped. With the storage credentials available, export and apply the deletion records offline:

   ```python
   from pathlib import Path
   from finchvox.config import resolve_config
   from finchvox.duckdb_capture import DuckDBCapture

   ledger = Path("latest-deletions.json")
   current, _ = resolve_config(Path("current.yaml"))
   restored, _ = resolve_config(Path("restored.yaml"))

   source = DuckDBCapture(current.server.data_dir, recording_settings=current.recording_store, existing_only=True)
   try:
       source.write_deletion_ledger(ledger)
   finally:
       source.close()

   target = DuckDBCapture(
       restored.server.data_dir, recording_settings=restored.recording_store, isolated_restore=True, existing_only=True,
   )
   try:
       target.apply_deletion_ledger(ledger)
   finally:
       target.close()
   ```

3. Start only the restored copy on loopback with `finchvox start --config restored.yaml`. Verify that a deleted call is absent from replay and analysis, that its objects are gone from the isolated prefix, and that a retained call still plays. Check a retained recording's checksum against the backup before using the restored copy.
