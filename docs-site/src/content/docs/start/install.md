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

Open the one-time setup link printed in `docker logs finchvox` and create the first admin. On a server whose logs others can read, [name the first admin in the configuration](../../reference/settings/#create-the-first-admin-from-the-configuration) instead. The **Sessions** list is empty until your agent sends data. The port is bound to this machine only, over plain HTTP. The `finchvox-data` volume keeps sessions and accounts when the container is stopped or replaced. For access from other machines, see [accounts and HTTPS access](../../reference/settings/#accounts-and-https-access).

`main` follows the latest commit. To stay on one release, use its version instead, such as `ghcr.io/abdo-eid/finchvox:0.1.0`; release images are published from 0.1.0 onward. If you need to build the image yourself, see [Docker Compose and networking](../../examples/docker/).

## Without Docker

Install [uv](https://docs.astral.sh/uv/getting-started/installation/) and Git. Finchvox supports Python 3.12–3.14.

```sh
uv tool install --python 3.13 "finchvox @ git+https://github.com/Abdo-Eid/finchvox.git@main"
finchvox start
```

To sign the command line in with `finchvox login`, install the `cli` extra, which adds the OS credential store support: `uv tool install --python 3.13 "finchvox[cli] @ git+https://github.com/Abdo-Eid/finchvox.git@main"`. Without it, `login` and `logout` stop with a clear error; read commands still work with `FINCHVOX_API_KEY`. The Docker image does not include it, so use `FINCHVOX_API_KEY` there.

Keep the Git URL: installing `finchvox` by name from PyPI gets the upstream package. If the command isn't on your path, run `uv tool update-shell` and reopen your terminal. Leave Finchvox running. On the first start it opens a one-time setup link in your browser (and prints it) to create the first admin. Later starts reuse the same data directory (`~/.finchvox` by default), so your calls, account and upload credentials stay until you delete them; see [how long data is kept](../../reference/data-and-privacy/#how-long-data-is-kept).

## Before connecting the agent

If you used an earlier development build, [start with a clean data directory](../../reference/data-and-privacy/#start-with-a-clean-data-directory).

If you already have a room-based LiveKit agent (Agents 1.8.9+), continue to [Connect a LiveKit agent](../connect/). If a different app answers on port `3000`, check [Troubleshooting](../../guides/troubleshooting/).
