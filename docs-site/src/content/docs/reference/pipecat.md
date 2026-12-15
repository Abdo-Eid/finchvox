---
title: Pipecat compatibility
description: Use the optional Pipecat integration and understand which platform this fork develops.
---

This fork develops the LiveKit integration first. Pipecat compatibility is maintained, but does not receive new Pipecat-only features. The supported baseline is Pipecat 1.14 or newer.

## Install and connect

From the Finchvox checkout, install the optional Pipecat dependencies:

```sh
uv sync --extra pipecat
```

[Issue an upload credential](../../start/connect/#create-the-first-admin-and-a-key) and set `FINCHVOX_URL` (default `http://127.0.0.1:3000`) and `FINCHVOX_UPLOAD_TOKEN` in the bot's environment. Then initialize Finchvox and add `FinchvoxProcessor()` to the pipeline (the chain of steps that handle the call):

```python
import finchvox.pipecat

finchvox.pipecat.init(service_name="my-pipecat-bot")  # url= and token= override the variables
processor = finchvox.pipecat.FinchvoxProcessor()      # uses init()'s connection
```

`init()` sends traces and logs over OTLP/HTTP and checks the credential in the background. The processor takes no endpoint or token of its own. The old `finchvox.init()` and `FinchvoxProcessor(endpoint=...)` no longer exist.

Set `enable_tracing=True` on your `PipelineWorker`. The Finchvox processor disables itself if tracing is off or `init()` was not called. See the [Pipecat example projects](https://github.com/Abdo-Eid/finchvox/tree/main/examples/pipecat) for pipeline placement. Don't use the LiveKit-specific hooks or environment variable with Pipecat.

## How the audio is sent

The processor uploads the conversation audio in numbered WAV parts during the call (`PUT /ingest/v1/calls/{trace_id}/recording/parts/{n}`), five seconds each by default, so a crash keeps what was already sent. When the pipeline ends, the processor calls `POST .../recording/complete`. Finchvox then compresses the parts into one Opus file right away if ffmpeg is available. Otherwise it finishes idle parts on its timer.

To compress in Docker, set `FINCHVOX_INSTALL_FFMPEG=true` and rebuild. See [Compose settings](../../examples/docker/#compose-settings). Without ffmpeg, Finchvox keeps the parts uncompressed.

If more audio arrives while Finchvox is compressing a session, it keeps the parts and retries. If the session already has compressed audio, the next pass includes the late parts. Until then, replay still uses the last completed recording.
