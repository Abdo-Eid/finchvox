---
title: Data and privacy
description: Know what is stored locally, what may still go to LiveKit Cloud, and how to manage saved calls.
---

## What's in a session

A session can contain audio, transcripts, tool inputs and results, traces, and Python logs. Treat the session directory and any downloaded zip as sensitive. By default the data directory is `~/.finchvox`; Compose uses a [named volume](../../examples/docker/#back-up-or-move-sessions). Finchvox does not send product usage reports.

Finchvox has no login and binds to `127.0.0.1` by default. Keep it on your machine. If access from other machines is needed, add authentication and TLS (encrypted transport) before making it reachable.

## API access

The [analysis API and tools](../analysis/) return selected fields such as timing, tool names, service labels, and replay links. They leave out transcripts, audio, and tool inputs and results. A client that can reach the whole server can also request the full trace or use routes that import, replace, and delete sessions. A replay link opens the regular replay page, which loads the full trace.

Use test calls when trying an analyst client locally. Before sharing an instance, limit analysts to the reads they need and protect agent uploads separately. A hosted model can receive data from its client even when Finchvox runs on your machine.

## What goes to LiveKit Cloud

[Redirecting SDK uploads](../../start/connect/) changes where the SDK sends observability data, not where media or models run. The [Python integration](../../guides/python-integration/) sends a separate copy to Finchvox without disabling LiveKit's own uploads.

[LiveKit Cloud redaction](https://docs.livekit.io/testing/observability/pii-redaction/#coverage) is off by default. When enabled, LiveKit attempts to remove detected personal information from recordings stored in Cloud; it does not guarantee complete removal or redact the audio and transcript copies sent to Finchvox. Treat local replays and downloaded archives as sensitive. The SDK may strip sensitive attributes from traces before export, which does not redact the audio or transcript.

Do not assume `record=True` is local-only with LiveKit Cloud. Review your LiveKit recording settings before turning it on. If you use the Python integration, `allow_pii=False` strips conversational content from exported spans but does not redact separately exported logs, reports, or recordings.

## Move or remove a session

Download a saved session from its session page. To load that zip elsewhere, use **Import session** on the destination Finchvox's **Sessions** list. An import with the same session ID replaces the saved copy; uploads already in progress can still add evidence afterward. End the call first if you want the archive to be the only evidence in the replacement. Check it for sensitive data before sharing.

Use **Delete session** on the session page to remove the local copy. The analysis index drops the session on its next refresh. End the call first so incoming data doesn't create it again. Deleting a session in Finchvox does not remove copies from LiveKit Cloud, `console-recordings/`, or any downloaded archive.
