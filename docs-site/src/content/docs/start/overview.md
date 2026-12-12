---
title: Overview
description: Learn what Finchvox captures and choose a path to your first replay.
next: true
---

Finchvox lets you replay a LiveKit voice-agent call on your machine. Audio, transcripts, logs, and the trace—the timed steps the agent took—share one timeline.

## Choose a starting point

- **I have a LiveKit agent.** [Start Finchvox](../install/), [connect the agent](../connect/), then finish a test call and [open the replay](../replay/).
- **I need an agent to test with.** Start with the [runnable LiveKit example](../../examples/livekit-agent/).
- **I just want to see a replay.** Try the [interactive synthetic session](../replay/#try-a-synthetic-session) without installing anything.

## What stays local

Finchvox runs on your machine. Call data stays in a local database, and finished recordings stay on disk by default. You can [store finished recordings in S3-compatible storage](../../reference/settings/#where-recordings-are-stored). The call and the replay use separate paths:

```text
Live call: Caller <--> LiveKit <--> Agent
Uploads:   Agent --> Finchvox
Replay:    Browser <--> Finchvox
```

Your agent sends traces and logs as it works, then sends its session report and a finished recording when configured to do so. Finchvox receives those uploads rather than listening to LiveKit server traffic.

Your LiveKit server and model providers still handle the call and inference as configured. See [Data and privacy](../../reference/data-and-privacy/) before recording real calls.

Finchvox is an independent open-source project, not affiliated with or endorsed by LiveKit.
