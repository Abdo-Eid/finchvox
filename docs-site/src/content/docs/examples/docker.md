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

With the default HTTP port, the address depends on where the agent runs:

```text
Agent on the host         --> localhost:3000
Agent on the same network --> finchvox:3000
```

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
| `FINCHVOX_INSTALL_FFMPEG` | `false` | Set to `true` to compress Pipecat audio chunks into one Opus file. LiveKit finished recordings don't need ffmpeg. |

Run `docker compose up -d` again to apply port changes; add `--build` for ffmpeg changes. These variables configure Docker. For example, with `FINCHVOX_HTTP_PORT=3100`, a room agent on the host uses `LIVEKIT_OBSERVABILITY_URL=http://localhost:3100`; a Python agent on the host passes `http_endpoint="http://localhost:3100"` to `init_livekit()`. Other containers on the same Compose network still use `finchvox:3000`.

### Finchvox settings in Docker

The image sets `FINCHVOX_SERVER__HOST=0.0.0.0` and `FINCHVOX_SERVER__DATA_DIR=/data` inside the container. These environment values override `server.host` and `server.data_dir` in a mounted YAML file. To change either value, override the container environment or pass the corresponding CLI flag. If you move the data directory, mount its volume at the new path. Compose passes through `FINCHVOX_COLLECTOR__MAX_UPLOAD_MB` if set in the Compose environment. For other [Finchvox settings](../../reference/settings/), put this in `compose.override.yaml` beside `compose.yaml`:

```yaml
services:
  finchvox:
    command: ["finchvox", "start", "--config", "/etc/finchvox/finchvox.yaml"]
    volumes:
      - ./finchvox.yaml:/etc/finchvox/finchvox.yaml:ro
```

Keep listener ports at their defaults inside the container. Changing them also requires changing the container side of the port mappings and, for HTTP, the image's health check. If you increase Finchvox's shutdown deadline, give Docker a longer stop timeout using Compose's `stop_grace_period` or `docker stop --timeout`. If using S3, make credentials available separately to the container; keep them out of the mounted YAML. If a recording volume is mounted separately at `/data/recordings`, include it in your backup.

### Back up or move sessions

Compose mounts a named volume at `/data`. It survives rebuilds, restarts, and `docker compose down`. Stop Finchvox before copying it. This captures the database, store binding, and recordings saved in the default local volume:

```sh
docker compose stop finchvox
docker compose cp finchvox:/data ./finchvox-backup
docker compose start finchvox
```

Before starting Finchvox again, [back up the S3 prefix or separately mounted recordings](../../reference/data-and-privacy/#back-up-the-data-directory) if you use either. Before serving an [older restore](../../reference/data-and-privacy/#restore-an-older-backup), apply later deletion records.

Use the UI to [export and import individual sessions](../../reference/data-and-privacy/#move-or-remove-a-session). `docker compose down -v` deletes the named volume, including the database and default local recordings. It does not delete objects from S3. Temporary files created during imports, downloads, and merged audio playback also use space inside Docker.

## Notes for Windows

- **If another app answers on `localhost`:** see [Troubleshooting port 3000](../../guides/troubleshooting/#a-different-app-opens-on-port-3000).
- **Prefer the named volume to a Windows folder.** A host folder such as `D:\finchvox-data` makes Docker Desktop pass file writes through to Windows. A named volume stays on Docker's Linux disk and avoids this overhead.
