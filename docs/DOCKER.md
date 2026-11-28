# Running Finchvox in Docker

The documentation site now owns the user instructions. The links below open the Markdown source in this checkout, so they work even before a site deployment. This guide keeps the instructions for publishing and testing Finchvox images.

## Pull a prebuilt image

See [Run Finchvox with Docker](../docs-site/src/content/docs/start/install.md).

## Publishing the image

The [Publish Finchvox image](../.github/workflows/image.yml) workflow runs on `main` and can also be started manually from the Actions tab. It builds for Linux `amd64` and `arm64`, reusing cached Docker layers per architecture. Each runner smoke-tests its built image without rebuilding. Only after both pass does the workflow publish the combined `main` and `sha-<commit>` tags to GitHub Container Registry (GHCR).

On first publish, GitHub creates the package as private. In the package's settings, change **Visibility** to **Public**, then test `docker pull ghcr.io/abdo-eid/finchvox:main` from a Docker client not logged in to GHCR. Also open the local dashboard after starting that image before advertising the quickstart link. Until the public image is available, use the source build below.

## Start and stop

See [Start Finchvox with Compose](../docs-site/src/content/docs/examples/docker.md#start-finchvox).

## Connecting an agent

See [Connect your agent across Docker networks](../docs-site/src/content/docs/examples/docker.md#connect-your-agent).

## Privacy

See [Data and privacy](../docs-site/src/content/docs/reference/data-and-privacy.md).

## Settings

See [Compose settings](../docs-site/src/content/docs/examples/docker.md#compose-settings) for ports, import size, and optional Pipecat audio compression.

## Your data

See [Back up or move sessions](../docs-site/src/content/docs/examples/docker.md#back-up-or-move-sessions).

## Notes for Windows

See [Notes for Windows](../docs-site/src/content/docs/examples/docker.md#notes-for-windows).

## Testing the image

The configuration checks in `tests/test_docker.py` run with the normal test suite. The smoke test builds and runs the real container. It checks health, that the served UI files match this checkout, receives a span over OTLP, uploads and downloads a recording, runs as non-root, stops cleanly and keeps data across a restart. It takes a minute or so, so it only runs when asked:

```bash
FINCHVOX_DOCKER_TESTS=1 uv run --extra dev pytest tests/test_docker.py
```

In PowerShell, set the variable first with `$env:FINCHVOX_DOCKER_TESTS = "1"`.

## Image size

**Historical comparison, 2026-11-07:** Building without Uvicorn's optional packages brought the image from 201 MB to 177 MB. Finchvox now installs plain Uvicorn by default, so the Docker build no longer needs a separate package exclusion list. A build with the optional ffmpeg package was about 625 MB. These are past measurements, not size guarantees for the published image.

The tested base was `python:3.13-slim`, the official Python image on Debian 13 ("trixie"). It accounted for about 118 MB of the image. All four variants started, served the UI and turned a real span into a session:

| Variant | What changes | Size | Ready in |
|---|---|---|---|
| A: before | With Uvicorn's extras | 201 MB | 1.2 s |
| **B: chosen** | Same base, without Uvicorn's extras | 177 MB | 1.2 s |
| C | B, plus no precompiled bytecode | 165 MB | 2.0 s |
| D | B on `python:3.13-alpine` instead of Debian | 105 MB | 1.9–2.2 s |

B was chosen as the safe option: same Debian base, same startup time. C saves little and starts slower. D is much smaller because Alpine Linux is, but it uses a different C library (musl instead of glibc): some Python packages run slower on it, and a future dependency without an Alpine build would fail the image build. D remains an option if image size becomes more important.

### Uvicorn's extras

Uvicorn runs Finchvox's UI, API, and HTTP uploads, including LiveKit's no-code telemetry path. Finchvox uses plain `uvicorn`; `[standard]` is an optional bundle. According to [Uvicorn's installation docs](https://github.com/encode/uvicorn/blob/master/docs/installation.md), it includes:

| Package | What Uvicorn uses it for | Used by Finchvox? |
|---|---|---|
| `uvloop` | A faster replacement for Python's built-in event loop, the part that juggles many requests at once | Yes, automatically when installed |
| `httptools` | A faster parser for incoming HTTP requests | Yes, automatically when installed |
| `websockets` | Live two-way browser connections | No: the UI loads everything with plain HTTP requests |
| `watchfiles` | Restarting the server when code changes (`--reload`) | No: a development convenience Finchvox does not enable |
| `python-dotenv` | Reading settings from a `.env` file (`--env-file`) | No: Finchvox starts Uvicorn from its own code |
| `PyYAML` | Reading a YAML logging configuration (`--log-config`) | No, for the same reason |

Without them, Uvicorn falls back to Python's built-in event loop and its own pure-Python HTTP parser (`h11`), which already comes with plain Uvicorn.

Whether they help this project:

- **Only HTTP can be affected.** That includes the UI, recording uploads and traces and logs sent through `LIVEKIT_OBSERVABILITY_URL`. The separate gRPC collector does not use Uvicorn.
- **Finchvox is a local, one-person tool.** The speed-ups matter most for servers handling many requests at once. Measured startup was the same with and without them (1.2 s).
- **Where they could still matter:** large uploads or downloads, and a busy UI if many people ever share one Finchvox. That has not been measured.

## Later: environment-variable configuration

**Status: not implemented; recorded for later.**

Finchvox reads its settings only from command-line flags such as `--host`, `--data-dir` and `--max-upload-mb`. Containers are more commonly configured through environment variables, for example `FINCHVOX_HOST=0.0.0.0`, which is the approach recommended by the [Twelve-Factor App](https://12factor.net/config) guidelines. It would help because:

- the same image could be configured by any container platform, such as Kubernetes or a hosting service, without overriding its start command;
- settings could live in one `.env` file and be changed without editing `compose.yaml`;
- secrets, if Finchvox ever gains authentication, are normally passed this way.

A likely design is for each flag to fall back to a `FINCHVOX_` environment variable, with the flag winning when both are set. Today `compose.yaml` works around the gap by passing flags in its `command`, which is enough for a single machine.
