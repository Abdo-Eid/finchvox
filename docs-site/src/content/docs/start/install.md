---
title: Install Finchvox
description: Start the local dashboard with Docker, or install the Finchvox fork from Git with uv.
prev: true
next: true
---

## With Docker

Start Docker or Docker Desktop. These commands download Finchvox and run it on your machine. You don't need a source checkout or Python install.

```sh
docker pull ghcr.io/abdo-eid/finchvox:main
docker run -d --name finchvox -p 127.0.0.1:3000:3000 -v finchvox-data:/data ghcr.io/abdo-eid/finchvox:main
```

Open [localhost:3000](http://localhost:3000). The **Sessions** list is empty until your agent sends data. The port is bound to this machine only because Finchvox has no login. The `finchvox-data` volume keeps sessions when the container is stopped or replaced.

If you need to build the image yourself, see [Docker Compose and networking](../../examples/docker/).

## Without Docker

Install [uv](https://docs.astral.sh/uv/getting-started/installation/) and Git. Finchvox supports Python 3.12–3.14.

```sh
uv tool install --python 3.13 "finchvox @ git+https://github.com/Abdo-Eid/finchvox.git@main"
finchvox start
```

Keep the Git URL: installing `finchvox` by name from PyPI gets the upstream package. If the command isn't on your path, run `uv tool update-shell` and reopen your terminal. Leave Finchvox running and open [localhost:3000](http://localhost:3000).

## Before connecting the agent

If you used an earlier development build, [start with a clean data directory](../../reference/data-and-privacy/#start-with-a-clean-data-directory).

If you already have a room-based LiveKit agent (Agents 1.8.9+), continue to [Connect a LiveKit agent](../connect/). If a different app answers on port `3000`, check [Troubleshooting](../../guides/troubleshooting/).
