---
title: Data and privacy
description: Know what is stored locally, what may still go to LiveKit Cloud, and how to manage saved calls.
---

## What's in a session

A session can contain audio, transcripts, tool inputs and results, traces, and Python logs. With the [Python integration](../../guides/python-integration/), it also keeps the speech recognizer's in-progress guesses at each caller sentence, which LiveKit includes in its session report. Treat the data directory, recording store, and downloaded ZIPs as sensitive. By default the data directory is `~/.finchvox`; Compose uses a [named volume](../../examples/docker/#back-up-or-move-sessions). Finchvox does not send product usage reports.

Finchvox always uses accounts. By default it binds to `127.0.0.1` over plain HTTP, and a signed-out browser sees only the sign-in page. For network access, use [HTTPS with a stated origin](../settings/#accounts-and-https-access). Finchvox manages team accounts and scopes analysis and upload credentials. Every upload goes through `/ingest` with a per-deployment upload credential; there is no unauthenticated collector and no gRPC port.

### How long data is kept

Finchvox never deletes a saved call on its own, so calls build up until you delete them. Stopping and restarting Finchvox keeps everything in the data directory: saved calls and audio, accounts, and upload credentials. A worker's upload address keeps working across restarts, and an upload credential never expires: it ends only when you replace it or stop accepting calls from that agent.

Only short-lived items expire:

| Item | Removed after |
| --- | --- |
| Uploads still waiting for a matching call, for example after Finchvox stopped mid-call | 24 hours ([`pending_upload_max_age_seconds`](../settings/)) |
| Password-reset links / invite links | 30 minutes / 24 hours |
| Browser sign-in | 30 days |
| Assistant and script keys | 30 days |
| Audit files | 30 days, or sooner at the disk limit |

Each `--data-dir` is a separate store with its own calls and accounts. If you pass a new folder on every run, for example a timestamped one for a demo, each run starts empty and the old folders stay on disk until you remove them. For day-to-day development, keep one data directory (the default `~/.finchvox` works). To start completely fresh, stop Finchvox and delete the data directory.

### Where call data goes

```text
Browser <-> Finchvox
              |-- DuckDB: call data, audio reference, playback start
              `-- Finished audio: local files OR S3-compatible objects
```

Finchvox looks up the saved call and streams the audio from the selected store. The browser uses Finchvox for playback with either backend. The database, pending uploads, and Pipecat audio parts stay on disk. See [how to configure the recording store](../settings/#where-recordings-are-stored).

## API access

A **Numbers only** key or CLI sign-in reads timing, model names, token counts, tool names, service labels and replay links, but never transcripts, audio, instructions, or tool inputs and results. It does read the [labels your agent sets](../../guides/label-and-measure/#label-calls) and the names and values of [measurements it records](../../guides/label-and-measure/#count-what-your-agent-confirms). Finchvox doesn't inspect label values, so keep personal data out of them; a measurement's own ID is only ever counted. An **Everything** key reads what its owner's browser can read in replay. A replay link opens the full trace only with a browser session, and an upload credential can only write evidence for its own deployment. The [Operations table](../analysis/#operations) lists the access each route needs.

Use test calls when trying a new [assistant](../../guides/connect-an-assistant/). A hosted model can receive data from its client even when Finchvox runs on your machine.

The server records sign-in, CLI sign-out, replay opens, reads of a call's content, ZIP downloads, timing queries, denials and administrative changes in `<data-dir>/audit/`. A content read includes a call's trace, transcript, exchanges, logs, exceptions, raw data, audio, and instruction excerpts in the call summary. To keep the log readable, Finchvox writes one `content_read` per account and call every 15 minutes, and opening the replay page counts as that call's read. Each named key has its own 15 minutes, so a second key reading the same call is still recorded. Each event is one JSON line with a format `version` (currently `1`), and includes the verified account where available, action, call ID when relevant, time and HTTP status. Reads made with a named key also record its name and ID. Audit files never include key secrets, query bodies, call content or individual audio ranges. Finchvox keeps up to 30 days and drops the oldest files sooner at the configured disk limit (32 MiB by default). Write failures appear in the server log and in **Settings → Team**.

The assistant endpoint uses the same audit log. Each recording sent through `/mcp` also gets its own `recording_read` entry, even when a recent transcript read already covered that call.

## What goes to LiveKit Cloud

[Redirecting SDK uploads](../../start/connect/) changes where the SDK sends observability data, not where media or models run. The [Python integration](../../guides/python-integration/) sends a separate copy to Finchvox without disabling LiveKit's own uploads.

[LiveKit Cloud redaction](https://docs.livekit.io/testing/observability/pii-redaction/#coverage) is off by default. When enabled, LiveKit attempts to remove detected personal information from recordings stored in Cloud; it does not guarantee complete removal or redact the audio and transcript copies sent to Finchvox. The detection runs on LiveKit Cloud, so a fully self-hosted setup has no LiveKit masking at all. Finchvox doesn't mask content either: it logs a warning when an upload says the job asked for redaction, and stores it as received. Treat local replays and downloaded archives as sensitive. The SDK may strip sensitive attributes from traces before export, which does not redact the audio or transcript. To keep transcripts and audio out of Finchvox, don't send them: see [choose what LiveKit uploads](../livekit-capture/#choose-what-livekit-uploads).

Do not assume `record=True` is local-only with LiveKit Cloud. Review your LiveKit recording settings before turning it on. If you use the Python integration, `allow_pii=False` strips conversational content from exported spans but does not redact separately exported logs, reports, or recordings.

## Move or remove a session

Download a saved session from its session page. To save several calls at once, or from a script, stop Finchvox and export them from the data directory:

```sh
finchvox sessions list --data-dir ./.finchvox-data
finchvox sessions export <session-id> <session-id> --output ./calls --data-dir ./.finchvox-data
finchvox sessions export --all --output ./calls --data-dir ./.finchvox-data
```

Each call becomes `finchvox_session_<session-id>.zip`, the same archive as the session page's download, and the audit log records it as a `zip_download` by `offline-cli`. It needs no account: anyone who can read the data directory already has every call. While Finchvox runs, the database is locked, so the command stops and says so; download from the session page instead.

To load that zip elsewhere, use **Import session** on the destination Finchvox's **Sessions** list. An import with the same session ID replaces the saved copy. An exact retry of an already attached redirected upload leaves the imported report and audio in place. New uploads can still add evidence, so end the call first if you want the archive to be the only evidence in the replacement. Check it for sensitive data before sharing.

Use **Delete session** on the session page. Only the operator can import, replace or delete a session. Replay and analysis hide the call together, and later uploads for the deleted trace cannot recreate it. Deletion does not remove copies in LiveKit Cloud, backups, `console-recordings/`, or exported ZIPs.

If the Sessions page says **Recording cleanup is pending**, Finchvox has hidden the session and will keep retrying cleanup while it runs. `DELETE /api/sessions/{session_id}` (a signed-in operator) can return `202` promptly during a slow upload or storage operation. It returns `204` once cleanup is complete; you can repeat it for the same session. If an S3 upload lost its response, the provider might still finish writing the audio later. Finchvox keeps that cleanup pending even if the object is currently absent. Check with the storage provider before treating those bytes as permanently removed.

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

A data directory from Finchvox 0.0.20 or later opens in a newer version. The first start of 0.1.0 renames 0.0.20's `evidence.duckdb` to `finchvox.duckdb` and logs that it did. When a version changes how calls are stored, it upgrades the tables in place at startup, inside one transaction, and logs that it did. A version never opens a directory written by a newer one, and changes nothing when it refuses. When a version changes the analysis tables (the rows the analysis API and CLI search), Finchvox rebuilds them from your saved calls at startup and logs its progress; with many saved calls this can take a few minutes. Calls, recordings, accounts, and keys are not changed, so everyone stays signed in and each agent's upload key keeps working.

A data directory last opened by 0.0.19 upgrades in two steps: start Finchvox 0.0.20 on it once, then the newer version. A newer version refuses the 0.0.19 folder without changing it and says which release to start first.

If you ran a development build from before 0.0.19, pass a new directory, for example `finchvox start --data-dir ./.finchvox-duckdb`. This includes earlier DuckDB builds without the current database version and recording keys. For S3-compatible storage, choose a fresh prefix as well. Export the sessions you want to keep as ZIPs in the previous build, then use **Import session** in the new build. Finchvox does not automatically migrate earlier databases or scan old session folders.

## Back up the data directory

Finchvox does not create scheduled backups. An operator makes a copy of the database and the audio it references together:

```text
Finchvox data directory/
|-- finchvox.duckdb        Call data and analysis
|-- recording-store.json   Which recording store this database owns (no secrets)
|-- running.json           While Finchvox runs: its process ID and address (no need to back up)
|-- logs/                  Short-term server log, 3 MB and 24 hours at most (no need to back up)
|-- recordings/            Finished audio, with local storage (the default)
`-- ...                    Pending and staging files
```

Stop Finchvox before making the backup so the database and recordings come from the same point in time. Always copy the entire data directory, including `recording-store.json`. Also copy any separately mounted local recording volume, or back up the configured S3 prefix, including the `.finchvox-store` and `.finchvox-generation` markers. A copy of the data directory alone does not include S3 audio.

For a container, see the [Docker volume backup example](../../examples/docker/#back-up-or-move-sessions). Use a session ZIP when you only need one saved call. Keep backups and ZIPs private; both can contain call audio and transcripts.

## Restore an older backup

Use a backup if the latest stored data is lost or unusable, for example after disk failure, accidental volume removal, or database corruption. If Finchvox stopped but its data is intact, restart it with the existing data. Calls made while Finchvox is unreachable may have missing evidence if the uploads never arrive.

A backup restores the data it captured. Restore it into a separate directory so you do not overwrite any later calls that still survive. Finchvox does not merge the two stores automatically. Use a newer backup if one exists, or transfer individual saved sessions as ZIPs.

An older backup can contain calls deleted since it was made. Finchvox records deletion identifiers in the live `finchvox.duckdb`. The offline export writes them to a JSON file at a path you supply; deleting a call does not automatically create that file. It contains no recording or transcript.

For local disk, use this Python example to export deletion records from the current store and apply them before serving an older backup, so later deletions stay in effect. Both directories must contain their existing `finchvox.duckdb` and `recording-store.json` files, and neither store can be open in a running server. Use a ledger exported by the current Finchvox version; it checks that the ledger belongs to the recording store.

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

Before serving an older backup, run `finchvox accounts reset-restored-access --config restored.yaml` while Finchvox is stopped. It clears saved credentials and teammates from the restore and disables the old operator password. Run `finchvox accounts recover-admin <name> --config restored.yaml`, then start the restored instance and use the reset link. Reinvite the currently authorized teammates and issue new upload credentials. Preserve any later audit files separately if you still have them.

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

3. Reset access as described above before starting an older copy. Start only the restored copy on loopback with `finchvox start --config restored.yaml`. Verify that a deleted call is absent from replay and analysis, that its objects are gone from the isolated prefix, and that a retained call still plays. Check a retained recording's checksum against the backup before using the restored copy.
