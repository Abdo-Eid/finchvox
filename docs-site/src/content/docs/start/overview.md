---
title: Overview
description: Learn what Finchvox captures and choose a path to your first replay.
next: true
---

Finchvox is open-source observability for LiveKit voice agents, running on your machine. It saves each call your agent makes, then lets you replay it, ask questions across calls, and let a coding assistant investigate.

## Choose a starting point

- **I have a LiveKit agent.** [Start Finchvox](../install/), [connect the agent](../connect/), then finish a test call and [open the replay](../replay/).
- **I need an agent to test with.** Start with the [runnable LiveKit example](../../examples/livekit-agent/).
- **I just want to see a replay.** Try the [interactive synthetic session](../replay/#try-a-synthetic-session) without installing anything.
- **I want my coding assistant to read calls.** [Connect Claude Code, OpenCode or ChatGPT desktop](../../guides/connect-an-assistant/) to a running Finchvox.

## How to use saved calls

**Replay one call.** Open **Sessions** in your browser to hear what happened on one call. Audio, transcripts, logs and the trace, the timed steps the agent took, share one timeline. If Finchvox is already running and you can reach it, you don't need to install anything to use replay.

**Ask across calls.** For a repeatable question, such as “Which calls had replies slower than three seconds?”, [ask across calls](../../guides/ask-across-calls/) from the command line, a script or a notebook. Every answer says how many calls it covers and links to the exact step, so you can open it in replay.

**Let an assistant investigate.** Give your coding assistant a key and ask in plain words: “Find a slow reply from the last hour and link me to the call.” It uses the same questions and call reads through [`/mcp`](../../guides/connect-an-assistant/).

## What stays local

Finchvox listens only on its own machine by default. Call data stays in a local database, and finished recordings stay on disk by default. You can [store finished recordings in S3-compatible storage](../../reference/settings/#where-recordings-are-stored). The call and the replay use separate paths:

```text
Live call: Caller <--> LiveKit <--> Agent
Uploads:   Agent --> Finchvox
Replay:    Browser <--> Finchvox
```

Finchvox doesn't join the LiveKit room or receive the live audio stream. Your voice agent sends traces and logs as it works, then sends its session report and a finished recording when configured to do so. If a call never reaches the agent and nothing is uploaded, Finchvox has no replay of it.

Where you store the replay doesn't change where the call runs. Telephony, LiveKit media, and speech or model processing can still use external services. See [Data and privacy](../../reference/data-and-privacy/) before recording real calls.

Finchvox is an independent open-source project, not affiliated with or endorsed by LiveKit. For AI tools reading these docs, an index is at [llms.txt](../../llms.txt).
