# <img src="ui/images/finchvox-logo.png" height="24" /> Finchvox — local session replay for LiveKit Agents

Finchvox helps you answer **“What happened in this voice-agent call, and why?”** Replay the audio and see the transcript, trace steps, logs, tool calls, handoffs, errors, and latency on the same timeline.

Finchvox runs the upload endpoint, storage, and dashboard on your machine. It sees what your agent sends, not the LiveKit server's media traffic. Use replay to debug one call, or [local analysis](docs-site/src/content/docs/reference/analysis.md#find-and-cite-a-slow-reply) to find evidence across saved LiveKit sessions.

**[Start with the Finchvox quickstart](https://abdo-eid.github.io/finchvox/start/overview/)** · [Documentation source](docs-site/) · [Runnable LiveKit example](examples/livekit/)

## UI

### Sessions

![Local sessions index](docs-site/src/assets/livekit-insights-sessions.png)

### Transcript + synchronized replay

![Local transcript and waveform](docs-site/src/assets/livekit-insights-transcript.png)

### Hierarchical trace waterfall + inspector

![Local trace waterfall and tool error inspector](docs-site/src/assets/livekit-insights-trace.png)

## Run from a checkout

With Docker running, use this from the repository root:

```sh
docker compose up -d --build
```

Open the one-time setup link printed in `docker compose logs finchvox` and create the first admin. Finchvox then shows **Connect your first agent**: create a credential, [connect your LiveKit agent](https://abdo-eid.github.io/finchvox/start/connect/), finish a call, and open it from the link that appears. For other setups, see [Install without Docker](docs-site/src/content/docs/start/install.md#without-docker) and [Docker Compose and networking](docs-site/src/content/docs/examples/docker.md).

Finchvox always uses accounts, listens only on your machine by default, and doesn't send product usage reports. For one internal team, use [HTTPS access](docs-site/src/content/docs/reference/settings.md#accounts-and-https-access). Your LiveKit media and models may still run elsewhere. See [Data and privacy](https://abdo-eid.github.io/finchvox/reference/data-and-privacy/) before capturing real calls.

## Development

Start with the [development guide](docs/DEVELOPMENT.md) for setup, tests, and app UI work. The [docs-site guide](docs-site/README.md) explains how to edit and preview the documentation. Pipecat remains available as a [maintenance-only integration](docs-site/src/content/docs/reference/pipecat.md).

See [server settings](docs-site/src/content/docs/reference/settings.md) for optional YAML configuration and S3-compatible recording storage. [Recording storage in Developer Notes](docs/DEVELOPER_NOTES.md#recording-storage) covers the storage design and verification.

## Upstream and license

Finchvox continues the MIT-licensed [upstream project's](https://github.com/finchvox/finchvox) [`livekit-agents` branch](https://github.com/finchvox/finchvox/tree/livekit-agents) from `74f2f77`. It is independent of LiveKit and is not affiliated with or endorsed by it. The `finchvox` package on PyPI belongs to the upstream project; use the documented [Git installation](docs-site/src/content/docs/start/install.md#without-docker) for this version.

See [LICENSE](LICENSE) and [CHANGELOG.md](CHANGELOG.md).
