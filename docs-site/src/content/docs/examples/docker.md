---
title: Docker Compose and networking
description: Build Finchvox from source with Docker Compose, connect agents across containers, and keep your session data.
---

For most setups, [pull and run the published image](../../start/install/). Use Docker Compose to build Finchvox from a checkout, or use the networking notes below when the agent runs in a container.

## Start Finchvox

Clone the [Finchvox fork](https://github.com/Abdo-Eid/finchvox) and start Compose:

```sh
git clone https://github.com/Abdo-Eid/finchvox.git
cd finchvox
docker compose up -d --build
```

Open [localhost:3000](http://localhost:3000). The container publishes the dashboard and HTTP collector on `3000` and the gRPC collector for Python integrations on `4317`. Both are reachable only from the machine running Docker by default.

Use `docker compose logs -f` to read server logs and `docker compose restart` to restart it. If you change Finchvox code or UI files in your checkout, rerun `docker compose up -d --build`: the container serves the copy built into the image.

## Connect your agent

| Where the agent runs | Upload URL for room calls | Python integration gRPC endpoint |
| --- | --- | --- |
| On the host running Compose | `http://localhost:3000` | `http://localhost:4317` |
| In a container on the same Compose network | `http://finchvox:3000` | `http://finchvox:4317` |

Set the upload URL using [`LIVEKIT_OBSERVABILITY_URL`](../../start/connect/) **or** pass the gRPC endpoint to [`init_livekit()`](../../guides/python-integration/). In the Python path, set `http_endpoint=` as well when the HTTP port is not `3000`. Don't use both integrations at once.

If you started the prebuilt image with `docker run` and use Python hooks from the host, recreate the container with `-p 127.0.0.1:4317:4317` in addition to its existing port and volume flags. Reuse the named volume to keep your sessions.

If the agent is in a different container, `localhost` refers to that container. Put both services on the same Docker network so the agent can use the Finchvox service name. When Finchvox instead runs directly on the host, Docker Desktop provides `host.docker.internal`; on Linux use an explicit host-gateway mapping. The host listener must be reachable from the container. Don't expose an unauthenticated collector to an untrusted network just to make this work.

## Change ports or back up sessions

### Compose settings

Put these values in the `.env` next to `compose.yaml`:

| Setting | Default | What it changes |
|---|---|---|
| `FINCHVOX_HTTP_PORT` | `3000` | Host port for the dashboard and HTTP uploads. |
| `FINCHVOX_GRPC_PORT` | `4317` | Host port for Python trace and log export. |
| `FINCHVOX_MAX_UPLOAD_MB` | `1024` | Largest session zip the UI accepts. |
| `FINCHVOX_INSTALL_FFMPEG` | `false` | Set to `true` to compress Pipecat audio chunks into one Opus file. LiveKit finished recordings don't need ffmpeg. |

Run `docker compose up -d` again to apply port or upload-limit changes; add `--build` for ffmpeg changes. These variables configure Compose, not the Finchvox CLI. For example, with `FINCHVOX_HTTP_PORT=3100`, a room agent on the host uses `LIVEKIT_OBSERVABILITY_URL=http://localhost:3100`; a Python agent on the host passes `http_endpoint="http://localhost:3100"` to `init_livekit()`. Other containers on the same Compose network still use `finchvox:3000`.

### Back up or move sessions

Compose mounts a named volume at `/data`. It survives rebuilds, restarts, and `docker compose down`. Back up the saved calls to a folder on the host before deleting the volume:

```sh
docker compose cp finchvox:/data ./finchvox-backup
```

Use the UI to [export and import individual sessions](../../reference/data-and-privacy/#move-or-remove-a-session). `docker compose down -v` deletes the volume and **every recorded session**. Temporary files created during imports, downloads, and merged audio playback also use space inside Docker, not directly on the host's filesystem.

## Notes for Windows

- **Check what answers on port 3000.** Docker publishes `127.0.0.1` (IPv4). A different app listening on the IPv6 address can answer `localhost` first. Check [the collector health endpoint](http://localhost:3000/collector/health) for `"service":"finchvox-collector"`. If another app answers, try `127.0.0.1` or [change Finchvox's port](#compose-settings).
- **Prefer the named volume to a Windows folder.** A host folder such as `D:\finchvox-data` makes Docker Desktop pass file writes through to Windows. A named volume stays on Docker's Linux disk and avoids this overhead.
- **Replacing a playing recording:** outside Docker on Windows, a file that's still open can cause a `409`. The Python uploader retries for about 31 seconds. The Linux container can replace the file while playback continues reading the old copy.
