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

Open the one-time setup link printed in `docker compose logs finchvox` and create the first admin. If others can read the container's logs, [name the first admin in the configuration](../../reference/settings/#create-the-first-admin-from-the-configuration) instead, for example from a Compose secret, and no code is printed. The container publishes one port, `3000`, for the dashboard, the analysis API and all uploads (`/ingest`). It is reachable only from the machine running Docker by default. The health check is `GET /health`.

Use `docker compose logs -f` to read server logs and `docker compose restart` to restart it. If you change Finchvox code or UI files in your checkout, rerun `docker compose up -d --build`: the container serves the copy built into the image.

## Connect your agent

The voice agent needs to reach Finchvox's address and hold an [upload credential](../../start/connect/#create-the-first-admin-and-a-key). On a hosted worker, `127.0.0.1` refers to the worker's own environment, not your laptop.

Finchvox answers only on its configured origin. With the Compose default, that origin is `http://127.0.0.1:3000`, and Finchvox rejects a request that arrives under another name or scheme with `400`. The consequence depends on where the agent runs:

| Where the agent runs | What to use |
| --- | --- |
| On the host running Compose | `http://127.0.0.1:3000` as `FINCHVOX_URL` or in `LIVEKIT_OBSERVABILITY_URL=http://127.0.0.1:3000/ingest/livekit/<token>`. |
| In another container or on another machine | Network access. Give Finchvox an HTTPS origin: mount a certificate and key, set `FINCHVOX_ACCESS__ORIGIN` to the address the agent uses, and make the agent trust the certificate's authority. A plain-HTTP origin must be loopback, so `http://finchvox:3000` and `host.docker.internal` are not accepted. See [accounts and HTTPS access](../../reference/settings/#accounts-and-https-access). |

Set the address with [`LIVEKIT_OBSERVABILITY_URL`](../../start/connect/) **or** the [Python integration's](../../guides/python-integration/) `FINCHVOX_URL` and `FINCHVOX_UPLOAD_TOKEN`. Don't use both integrations at once.

If you started the prebuilt image with `docker run`, no extra port is needed: `-p 127.0.0.1:3000:3000` carries uploads too.

## Change ports or back up sessions

### Compose settings

Put these values in the `.env` next to `compose.yaml`:

| Setting | Default | What it changes |
|---|---|---|
| `FINCHVOX_HTTP_PORT` | `3000` | Host port for the dashboard and every upload. Compose also derives the container's `FINCHVOX_ACCESS__ORIGIN` from it. |
| `FINCHVOX_INSTALL_FFMPEG` | `false` | Set to `true` to compress Pipecat audio chunks into one Opus file. LiveKit finished recordings don't need ffmpeg. |

Run `docker compose up -d` again to apply port changes; add `--build` for ffmpeg changes. These variables configure Docker. For example, with `FINCHVOX_HTTP_PORT=3100`, a room agent on the host uses `LIVEKIT_OBSERVABILITY_URL=http://127.0.0.1:3100/ingest/livekit/<token>`; a Python agent on the host sets `FINCHVOX_URL=http://127.0.0.1:3100`.

### Finchvox settings in Docker

The image sets `FINCHVOX_SERVER__HOST=0.0.0.0` and `FINCHVOX_SERVER__DATA_DIR=/data` inside the container. These environment values override `server.host` and `server.data_dir` in a mounted YAML file. To change either value, override the container environment or pass the corresponding CLI flag. If you move the data directory, mount its volume at the new path. Compose passes through `FINCHVOX_COLLECTOR__MAX_UPLOAD_MB` if set in the Compose environment. For other [Finchvox settings](../../reference/settings/), put this in `compose.override.yaml` beside `compose.yaml`:

```yaml
services:
  finchvox:
    command: ["finchvox", "start", "--config", "/etc/finchvox/finchvox.yaml"]
    volumes:
      - ./finchvox.yaml:/etc/finchvox/finchvox.yaml:ro
```

Keep the listener port at its default inside the container. Changing it also requires changing the container side of the port mapping and the image's health check. If you increase Finchvox's shutdown deadline, give Docker a longer stop timeout using Compose's `stop_grace_period` or `docker stop --timeout`. If using S3, make credentials available separately to the container; keep them out of the mounted YAML. If a recording volume is mounted separately at `/data/recordings`, include it in your backup.

For a container with [HTTPS access](../../reference/settings/#accounts-and-https-access), mount the certificate and key read-only, set `access.tls_certificate` and `access.tls_private_key`, and replace the published port list so only the HTTPS port is published. Keep `server.http_port: 3000` inside the container if the mapping ends in `:3000`, and set `access.origin` to the address and port clients actually use. Replace the image's HTTP health check with an HTTPS request to `/health`, using the issuing CA and a name or IP in the server certificate. This check does not need an account or upload credential.

For an agent in another container on the same Compose network, use the service name as the origin and in the certificate. For example, with a service called `finchvox`, the certificate names `finchvox` and Finchvox is configured with:

```yaml
environment:
  FINCHVOX_SERVER__HTTP_PORT: "3443"
  FINCHVOX_ACCESS__ORIGIN: https://finchvox:3443
  FINCHVOX_ACCESS__TLS_CERTIFICATE: /certs/server.pem
  FINCHVOX_ACCESS__TLS_PRIVATE_KEY: /certs/server.key
```

The agent container sets `FINCHVOX_URL=https://finchvox:3443` and trusts the issuing CA in both of the client's HTTP stacks: `SSL_CERT_FILE=/certs/ca.pem` for the credential check and call uploads, and `OTEL_EXPORTER_OTLP_CERTIFICATE=/certs/ca.pem` for traces and logs. Browsers and the CLI must then use the same name, `https://finchvox:3443`, because Finchvox answers on one origin only. Python 3.13 and later reject a certificate without an Authority Key Identifier; certificates from Caddy, mkcert, or an organization CA include it, but a hand-made test CA may not.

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
