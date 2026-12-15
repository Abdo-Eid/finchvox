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

## How to use saved calls

Open **Sessions** in your browser to hear what happened on one call and inspect the steps behind it. If Finchvox is already running and you can reach it, you don't need to install anything to use replay.

For a repeatable question across calls, such as “Which calls had replies slower than three seconds?”, use the [local analysis API or command line](../../reference/analysis/#find-and-cite-a-slow-reply). Open the result's evidence link in the browser to check the exact step.

## What stays local

Finchvox listens only on its own machine by default. Call data stays in a local database, and finished recordings stay on disk by default. You can [store finished recordings in S3-compatible storage](../../reference/settings/#where-recordings-are-stored). The call and the replay use separate paths:

```text
Live call: Caller <--> LiveKit <--> Agent
Uploads:   Agent --> Finchvox
Replay:    Browser <--> Finchvox
```

Finchvox doesn't join the LiveKit room or receive the live audio stream. Your voice agent sends traces and logs as it works, then sends its session report and a finished recording when configured to do so. If a call never reaches the agent and nothing is uploaded, Finchvox has no replay of it.

Where you store the replay doesn't change where the call runs. Telephony, LiveKit media, and speech or model processing can still use external services. See [Data and privacy](../../reference/data-and-privacy/) before recording real calls.

Finchvox is an independent open-source project, not affiliated with or endorsed by LiveKit.
