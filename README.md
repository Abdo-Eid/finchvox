# <img src="ui/images/finchvox-logo.png" height="24" /> Finchvox — local session replay for LiveKit Agents

Finchvox helps you answer **“What happened in this voice-agent call, and why?”** Replay the audio and see the transcript, trace steps, logs, tool calls, handoffs, errors, and latency on the same timeline.

Finchvox runs the collector, storage, and dashboard on your machine. It sees what your agent sends, not the LiveKit server's media traffic. It debugs one call at a time; it doesn't send alerts or track trends across calls.

**[Start with the Finchvox quickstart](https://abdo-eid.github.io/finchvox/start/overview/)** · [Documentation source](docs-site/) · [Runnable LiveKit example](examples/livekit/)

## UI

### Sessions

![Local sessions index](docs/livekit-insights-sessions.png)

### Transcript + synchronized replay

![Local transcript and waveform](docs/livekit-insights-transcript.png)

### Hierarchical trace waterfall + inspector

![Local trace waterfall and tool error inspector](docs/livekit-insights-trace.png)

## Run from a checkout

With Docker running, use this from the repository root:

```sh
docker compose up -d --build
```

Open <http://localhost:3000>, then [connect your LiveKit agent](https://abdo-eid.github.io/finchvox/start/connect/), finish a call, and open it in **Sessions**. For other setups, see [the LiveKit guide index](docs/LIVEKIT_LOCAL_SETUP.md) and the [Docker guide](docs/DOCKER.md).

Finchvox has no login, listens only on your machine by default, and doesn't send product usage reports. Your LiveKit media and models may still run elsewhere. See [Data and privacy](https://abdo-eid.github.io/finchvox/reference/data-and-privacy/) before capturing real calls or making Finchvox reachable from another machine.

## Development

Start with the [development guide](docs/DEVELOPMENT.md) for setup, tests, and app UI work. The [docs-site guide](docs-site/README.md) explains how to edit and preview the documentation. Pipecat remains available as a [maintenance-only integration](docs-site/src/content/docs/reference/pipecat.md).

## Upstream and license

Finchvox continues the MIT-licensed [upstream project's](https://github.com/finchvox/finchvox) [`livekit-agents` branch](https://github.com/finchvox/finchvox/tree/livekit-agents) from `74f2f77`. It is independent of LiveKit and is not affiliated with or endorsed by it. The `finchvox` package on PyPI belongs to the upstream project; use the documented [Git installation](docs-site/src/content/docs/guides/python-install.md) for this version.

See [LICENSE](LICENSE) and [CHANGELOG.md](CHANGELOG.md).
