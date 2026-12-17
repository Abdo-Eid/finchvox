import { base, site } from 'astro:config/server';

// The index for language models, served as both llms.txt and llm.txt. Links are
// written relative to the docs root and made absolute from the configured site and
// base, so moving the site only changes the Astro config.
const index = `# Finchvox

> Finchvox is a local session replay tool for LiveKit voice agents. It shows audio, transcripts, traces, logs, tool calls, and latency on one timeline.

These links point to the public documentation. The dashboard, collector, and session API run on your machine by default. This site does not provide access to your local instance or saved calls.

## Get started

- [Quickstart overview](start/overview/): Learn what Finchvox captures and choose a setup.
- [Install Finchvox](start/install/): Start the local dashboard with Docker or install it from Git with uv.
- [Connect a LiveKit agent](start/connect/): Redirect SDK observability uploads to your local collector.
- [Replay your first call](start/replay/): Walk through a synthetic session before replaying your own call.

## Setup & troubleshooting

- [Connect with Python](guides/python-integration/): Send a local copy without replacing LiveKit Cloud uploads.
- [Docker Compose and networking](examples/docker/): Build from source, connect containers, and preserve saved sessions.
- [Troubleshooting](guides/troubleshooting/): Diagnose missing sessions, recordings, transcripts, or analysis results.

## Examples

- [Run a complete LiveKit agent](examples/livekit-agent/): Run the included Python agent and make a test call.
- [Record a terminal voice call](examples/terminal-recording/): Capture a microphone call without joining a LiveKit room.

## Reference

- [Analysis API and CLI](reference/analysis/): Find and cite slow replies or tool errors, and query a local Finchvox instance from a script.
- [LiveKit capture and uploads](reference/livekit-capture/): See what the collector receives and how recordings and reports attach to calls.
- [Server and UI settings](reference/settings/): Look up ports, storage, upload limits, and display options.
- [Data and privacy](reference/data-and-privacy/): Understand what is stored locally and what may go to LiveKit Cloud.
- [Pipecat compatibility](reference/pipecat/): Read about the maintenance-only Pipecat integration.
`;

export function llmsIndex(): Response {
  const root = new URL(base.endsWith('/') ? base : `${base}/`, site);
  const text = index.replace(/\]\(([^)]+)\)/g, (_, path) => `](${new URL(path, root).href})`);
  return new Response(text, { headers: { 'Content-Type': 'text/plain; charset=utf-8' } });
}
