# <img src="ui/images/finchvox-logo.png" height="24" /> Finchvox — open-source observability for LiveKit voice agents

Open-source observability for LiveKit voice agents. Replay any call, ask questions across all of them, and let your coding assistant investigate what went wrong.

- **Replay one call.** Hear the audio and see the transcript, trace steps, logs, tool calls, handoffs, errors and latency on one timeline.
- **Ask across calls.** Compare releases, models and tools with [questions](docs-site/src/content/docs/guides/ask-across-calls.md) whose answers link to the exact steps.
- **Let an assistant investigate.** [Connect Claude Code, OpenCode or ChatGPT desktop](docs-site/src/content/docs/guides/connect-an-assistant.mdx) to read your calls over MCP.

Finchvox runs the upload endpoint, storage, and dashboard on your machine. It sees what your agent sends, not the LiveKit server's media traffic.

**[Start with the Finchvox quickstart](https://abdo-eid.github.io/finchvox/start/overview/)** · [Documentation source](docs-site/) · [Runnable LiveKit example](examples/livekit/)

## UI

### Sessions

![Local sessions index](docs-site/src/assets/livekit-insights-sessions.png)

### Transcript + synchronized replay

![Local transcript and waveform](docs-site/src/assets/livekit-insights-transcript.png)

### Hierarchical trace waterfall + inspector

![Local trace waterfall and tool error inspector](docs-site/src/assets/livekit-insights-trace.png)

## Quickstart

With Docker running, start the published image. There is nothing to build or clone:

```sh
docker run -d --name finchvox -p 127.0.0.1:3000:3000 -v finchvox-data:/data ghcr.io/abdo-eid/finchvox:main
```

Open the one-time setup link printed in `docker logs finchvox` and create the first admin. Finchvox then shows **Connect your first agent**: create a credential, [connect your LiveKit agent](https://abdo-eid.github.io/finchvox/start/connect/), finish a call, and open it from the link that appears. For other setups, see [Install without Docker](docs-site/src/content/docs/start/install.md#without-docker) and [Docker Compose and networking](docs-site/src/content/docs/examples/docker.md). To build from a checkout instead, run `docker compose up -d --build` from the repository root.

Finchvox always uses accounts, listens only on your machine by default, and doesn't send product usage reports. For one internal team, use [HTTPS access](docs-site/src/content/docs/reference/settings.md#accounts-and-https-access). Your LiveKit media and models may still run elsewhere. See [Data and privacy](https://abdo-eid.github.io/finchvox/reference/data-and-privacy/) before capturing real calls.

## Development

Start with the [development guide](docs/DEVELOPMENT.md) for setup, tests, and app UI work. The [docs-site guide](docs-site/README.md) explains how to edit and preview the documentation. Pipecat remains available as a [maintenance-only integration](docs-site/src/content/docs/reference/pipecat.md).

See [server settings](docs-site/src/content/docs/reference/settings.md) for optional YAML configuration and S3-compatible recording storage. [Recording storage in Developer Notes](docs/DEVELOPER_NOTES.md#recording-storage) covers the storage design and verification.

## Upstream and license

Finchvox continues the MIT-licensed [upstream project's](https://github.com/finchvox/finchvox) [`livekit-agents` branch](https://github.com/finchvox/finchvox/tree/livekit-agents) from `74f2f77`. It is independent of LiveKit and is not affiliated with or endorsed by it. The `finchvox` package on PyPI belongs to the upstream project; use the documented [Git installation](docs-site/src/content/docs/start/install.md#without-docker) for this version.

See [LICENSE](LICENSE) and [CHANGELOG.md](CHANGELOG.md).
