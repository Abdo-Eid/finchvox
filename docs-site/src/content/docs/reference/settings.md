---
title: Server and UI settings
description: Look up Finchvox's ports, storage, upload limits, and browser display settings.
---

## Configure the server

`finchvox start` uses built-in defaults. Pass `--config finchvox.yaml` to read a specific file; Finchvox does not search for a config file. An empty file uses the same settings as no file, and a partial file can change just one field:

```yaml
server:
  http_port: 8080
```

```sh
finchvox config validate --config finchvox.yaml
finchvox config show --config finchvox.yaml
finchvox start --config finchvox.yaml
```

Explicit CLI flags override environment variables, which override YAML and then built-in defaults. The retained flags are `--host`, `--port`, `--data-dir`, and `--max-upload-mb`. There is no gRPC port: Finchvox removed it, and `server.grpc_port` is now a configuration error. Use `FINCHVOX_` and double underscores between sections and field names in environment variables: for example, `FINCHVOX_SERVER__HTTP_PORT=8181` or `FINCHVOX_RECORDING_STORE__S3__ALLOW_HTTP=false`. Both inspection commands accept the same overrides as `start`.

Relative `data_dir` paths in YAML are relative to the YAML file. Relative paths supplied by a flag or environment variable are relative to the working directory. `~` expands to your home directory. Use `true` and `false` for booleans and unquoted integers for numeric settings. Unknown fields and duplicate YAML keys are errors.

`config show` prints effective settings and the source of each setting in JSON. It redacts the S3 endpoint, bucket, and prefix. Both commands work offline: they do not read DuckDB or check that a recording store is reachable or belongs to the database. Start Finchvox to check those things.

When changing the listener port, update `FINCHVOX_URL` or `LIVEKIT_OBSERVABILITY_URL` in the agent too. With Docker, [published host ports](../../examples/docker/#compose-settings) are configured separately.

## Configuration reference

This example lists all settings and their defaults. The ranges in comments are inclusive. All durations use whole seconds.

```yaml
version: 1                          # optional; only version 1 is supported
server:
  host: 127.0.0.1                   # bind address; anything else requires access.origin
  http_port: 3000                   # 1–65535; UI, timing API and uploads (/ingest)
  data_dir: ~/.finchvox             # DuckDB, local recordings, and upload staging
  shutdown_grace_seconds: 5        # 1–300; CLI process shutdown deadline after a stop signal
  log_file: true                   # short-term debugging log in <data_dir>/logs (3 MB, 24 hours)
collector:
  max_upload_mb: 1024              # 1–4096 MiB; UI ZIP request limit
recording_store:
  backend: local                   # local or s3
  stream_min_chunk_kib: 64         # 1–1024; obstore stream buffering threshold
  s3:
    bucket: null                   # required for S3; existing private bucket
    region: us-east-1
    endpoint: null                 # AWS endpoint for the region; otherwise an HTTP(S) origin
    prefix: null                   # required for S3; one dedicated key segment
    allow_http: false              # opt in to plain HTTP for trusted local testing
    request_timeout_seconds: 120  # 1–3600; applies to the whole S3 request
    connect_timeout_seconds: 5    # 1–120; must not exceed request_timeout_seconds
maintenance:
  compression_interval_seconds: 60         # 10–3600; scan for Pipecat WAV chunks to compress
  recording_reconcile_interval_seconds: 30 # 1–3600; retry recording cleanup
  pending_upload_check_seconds: 30         # 1–3600; retry attaching redirected LiveKit uploads
  pending_upload_max_age_seconds: 86400    # 60–604800; expire uploads still missing a matching trace
  pending_upload_limit: 8                  # 1–128; number of redirected uploads waiting on disk
access:
  origin: null                             # address clients use; null derives it from a loopback bind
  tls_certificate: null                    # PEM certificate and any intermediate certificates
  tls_private_key: null                    # PEM private key
  audit_max_mb: 32                         # 1–1024 MiB; older audit data can be removed sooner at this limit
  first_admin: null                        # account created at the first start instead of a setup code
  first_admin_password: null               # its password, 15–128 characters; or use the file below
  first_admin_password_file: null          # file holding that password; one of the two is needed
```

The pending upload check interval cannot exceed the maximum age. Lowering the maximum age can expire unmatched uploads already on disk. Raising the pending upload limit can increase disk use. The check interval is a fallback; new traces can wake the attachment worker sooner.

On a stop signal, `finchvox start` gives the HTTP listener and background work up to `shutdown_grace_seconds` to finish. If a storage call is still blocked at the deadline, the process exits with status `1`. Finchvox retries unfinished recording cleanup from its saved records on restart. An S3 upload whose outcome is unknown [stays pending until the provider confirms it cannot finish](../data-and-privacy/#resolve-a-pending-s3-deletion).

The ZIP import also caps total expanded size at 10× the request limit and the combined JSON and JSONL size at ¼ of the limit. Agent upload limits are separate. `stream_min_chunk_kib` sets the minimum size of a chunk returned by obstore, except for the final chunk. Chunks can be larger than the minimum; this setting does not cap memory use.

## The server log file

`finchvox start` also writes what it prints to `<data_dir>/logs/finchvox.log`, so you or an agent helping you can look at the last few hours after the terminal is closed. It is for short-term debugging only; the [audit log](../data-and-privacy/#api-access) is the long-term record of who did what. It keeps INFO messages and above, starts a new file at 1 MB or after 24 hours, keeps two older files (3 MB at most), and deletes anything older than 24 hours. Upload keys and one-time codes are removed from request lines before they are written, as in the terminal. Set `server.log_file: false` (or `FINCHVOX_SERVER__LOG_FILE=false`) to turn it off, for example in a container where `docker logs` already keeps the output.

## Where recordings are stored

Finished recordings default to `<data_dir>/recordings/`. For an attached volume, mount it at that directory and include it in backups. To use S3-compatible storage for a new data directory:

```yaml
server:
  data_dir: ./data-s3
recording_store:
  backend: s3
  s3:
    bucket: my-recordings
    endpoint: https://s3.example.com
    prefix: finchvox
```

Save it as `finchvox.yaml` and run `finchvox start --config finchvox.yaml`. Use an existing private bucket and a dedicated prefix containing only letters, digits, underscores, or hyphens. S3 credentials come from the environment (for example, `AWS_ACCESS_KEY_ID`, `AWS_SECRET_ACCESS_KEY`, and, for temporary credentials, `AWS_SESSION_TOKEN`) or the hosting environment's role. Set the endpoint through Finchvox configuration; unset `AWS_ENDPOINT`, `AWS_ENDPOINT_URL`, and `AWS_ENDPOINT_URL_S3`.

Use a bucket that has **never had versioning enabled** and leave versioning off. A versioned or suspended bucket can retain older copies of deleted recordings. Check the bucket in your provider's console, or run `aws s3api get-bucket-versioning --bucket my-recordings` (add `--endpoint-url https://s3.example.com` for a compatible provider). The result must not report `Enabled` or `Suspended`. Finchvox does not check this setting at startup. Configure the provider to expire incomplete multipart uploads, which can retain parts of interrupted recordings.

Finchvox saves an ownership marker in the store and its binding in `recording-store.json`. Startup refuses a different store for a bound data directory. To move individual saved calls to a different store, [export their ZIPs and import them into a new data directory](../data-and-privacy/#move-or-remove-a-session). For disaster recovery, [back up the database and recording store together](../data-and-privacy/#back-up-the-data-directory). DuckDB, pending uploads, and Pipecat chunks remain on local disk.

## Accounts and HTTPS access

Finchvox always uses accounts and permissions. There is no login-free mode and no separate "shared mode". Only the transport differs:

- **On this machine.** `finchvox start` binds `127.0.0.1` and serves plain HTTP at `http://127.0.0.1:3000`. The first start prints a one-time first-admin setup code (valid for one hour; each restart prints a new one until the first admin exists), unless [the configuration names the first admin](#create-the-first-admin-from-the-configuration). Open the address, choose **Create first admin**, enter the code, and set a password of 15 to 128 characters. A signed-out browser sees the sign-in page.
- **Over a network.** Any bind other than loopback requires `access.origin`, the address clients type. An HTTP origin must use a loopback host, so reaching Finchvox from another machine or container needs HTTPS (`access.tls_certificate` and `access.tls_private_key`).

The same data directory keeps its accounts when you switch between HTTP and HTTPS. The browser cookie is named `finchvox` over HTTP and `__Host-finchvox` over HTTPS.

Start with a new data directory and synthetic calls. For example, use the following configuration with a trusted PEM certificate that lists `127.0.0.1` as an IP address:

```yaml
server:
  host: 127.0.0.1
  http_port: 3443
  data_dir: ./finchvox-shared-data
access:
  origin: https://127.0.0.1:3443
  tls_certificate: /path/to/server-chain.pem
  tls_private_key: /path/to/server-key.pem
```

Run `finchvox start --config finchvox.yaml`. Open the configured origin in a browser and enter the one-time setup code printed on the server. If the code expires before setup, restart Finchvox to issue another. After the first admin exists, restarting cannot reopen setup. Anyone who can read the server's output while the code is valid can use it first, and on a server that output often goes to a log others can read, such as `docker logs`: create the admin right after the first start, or create it from the configuration as described below. In **Settings → Team** (the **Manage team** button on the Settings page), create a copyable invitation for each teammate. Teammates set their own passwords and can replay and download every published call. The operator can also import or replace ZIPs and delete calls.

To move to the company LAN, bind the listener to the server's private address and use that address in `access.origin` and the certificate. Keep the listener private to the intended network and trust the issuing certificate authority on each client. The origin is exact: use the same scheme, address and port in the browser, CLI, and every agent's `FINCHVOX_URL`. A request that arrives with a different scheme or `Host` gets `400`. The HTTP health check, `GET /health`, stays available without an account and contains no call data. Swagger (`/docs`) and ReDoc are off because they load assets from a CDN; the machine-readable `/openapi.json` is served to signed-in browsers (the Sessions page links to it as **API reference (JSON)**).

For local certificates, use an organization-issued certificate or an internal certificate authority. [Caddy can serve local HTTPS](https://caddyserver.com/docs/automatic-https#local-https) using its own private authority. If Caddy fronts Finchvox, point it at Finchvox's private HTTPS listener, verify Finchvox's upstream certificate, and forward the original `Host` header; Finchvox checks the scheme of the request it receives and does not trust proxy headers. Configure Finchvox's `access.origin` with the browser-facing address. Clients still need to trust the local authority that signed the certificate they connect to; running Caddy in a container does not install its root certificate on the host. Leave proxy access logging off for the sign-in, onboarding and `/ingest` routes so invite and reset links and upload credentials do not appear in logs. Caddy is not needed to add upload credentials: agents send their own.

### Create the first admin from the configuration

To skip the setup code, name the first admin in the configuration. At its first start, Finchvox creates that account and prints no code, so browser setup is never open. Give the password directly or, like PostgreSQL's `POSTGRES_PASSWORD_FILE`, from a file:

```yaml
access:
  first_admin: operator
  first_admin_password_file: /run/secrets/finchvox_admin
```

As environment variables, these are `FINCHVOX_ACCESS__FIRST_ADMIN` and `FINCHVOX_ACCESS__FIRST_ADMIN_PASSWORD_FILE`, or `FINCHVOX_ACCESS__FIRST_ADMIN_PASSWORD` for the password itself. Prefer the file on a server: a password written in a YAML file that is committed, or in an environment variable, can be read by anyone with the repository or with access to the container's settings (`docker inspect`), while a file can come from Docker or Kubernetes secrets, systemd credentials, or a file only the server account can read. A relative path in the YAML is relative to the YAML file. Finchvox drops one trailing line break from the file.

The settings are used only while no account exists. Once one does, they change nothing, so you can delete the password file after the first start, and changing them later can't reset anyone's password. If the file can't be read or the password isn't 15 to 128 characters, Finchvox stops and says why instead of printing a setup code.

### Let a deployment send calls

Every upload goes to the one listener under `/ingest` and needs an upload credential for the deployment that sends it, such as `worker-a`. The pages call this credential the agent's **upload key**. As an operator, open **Settings → Team**, type the name under **Add an agent**, and choose **Create key**. Finchvox shows copy-ready settings once. With Finchvox stopped, `finchvox accounts issue-uploader worker-a --config finchvox.yaml` prints the same text. The key lasts one year. Each listed agent has **New key** and **Stop accepting calls** buttons; both ask for confirmation and invalidate the old key on later requests. Calls already accepted stay with that deployment. See [Connect a LiveKit agent](../../start/connect/#send-your-first-call) for the three ways to use it.

The deployment always comes from the credential, never from the request. Two deployments that send the same trace or job IDs stay separate calls.

To invite a teammate, type their account name under **Invite someone** in **Settings → Team** and copy the link to them. Invite links expire after 24 hours; an invited person's row has **New invite link** and **Cancel invite**. If a teammate loses their password, choose **Reset password** on their row; the link expires after 30 minutes and revokes their current sessions when used. If the operator is locked out, stop Finchvox and run `finchvox accounts recover-admin operator --config finchvox.yaml` on the server, using the actual operator name. Restart and use the link printed by the command. After 10 wrong passwords within a minute for one account, sign-in to that account answers **Try again in one minute**; other accounts, people already signed in, and keys keep working. **Remove** on a teammate's row revokes their browser, CLI, and script access and any pending invitation. Their call evidence stays in place.

Finchvox checks the caller before it routes a request or reads an upload body. Any route not listed below answers `404`.

| Caller | Routes |
| --- | --- |
| Browser account | `GET /api/sessions`, the replay pages and their read routes, `GET` or `HEAD` for recording audio, and `GET /openapi.json`. |
| Content key (an account's, for an agent) | The browser account's `GET` and `HEAD` routes under `/api/`: the sessions list, each call's read routes, recording audio, and the download. Also the four [analysis operations](../analysis/#operations). Not the replay pages, operator routes or any write. |
| Timing credential | The four [analysis operations](../analysis/#operations), including the read-only `POST /api/v1/query`. |
| Upload credential (deployment) | Everything under `/ingest`: `POST /ingest/otlp/v1/{traces,logs,metrics}`, `PUT /ingest/v1/calls/{trace_id}/environment`, `PUT /ingest/v1/calls/{trace_id}/recording`, `PUT /ingest/v1/calls/{trace_id}/recording/parts/{n}`, `POST /ingest/v1/calls/{trace_id}/recording/complete`, `GET /ingest/v1/whoami`, `POST /ingest/livekit/session-report`, and the LiveKit SDK routes under `/ingest/livekit/<token>/observability/`. |
| Operator's browser | Team settings and the server configuration summary, `POST /api/sessions/upload`, and `DELETE /api/sessions/{session_id}`. |
| No credential | `GET /health`, the sign-in, setup, invite and reset pages, and static files. |

For the routes in detail, see [LiveKit capture and uploads](../livekit-capture/#send-calls-to-finchvox). For staff who need timing from a shell, see [timing access](../analysis/#timing-access).

### Let an AI agent read calls

An AI agent that reviews calls needs what you see in replay: transcripts, logs, the trace and audio. A timing key can't read those. Instead, sign in as the person responsible for the agent, open **Settings → Script and agent access**, and choose **Create content key**. Finchvox shows the key once, with an example:

```sh
curl -H "Authorization: Bearer <content key>" http://127.0.0.1:3000/api/sessions
curl -H "Authorization: Bearer <content key>" http://127.0.0.1:3000/api/sessions/<session-id>/conversation
```

The same key also asks [questions across calls](../analysis/) through the analysis API, so one key covers both finding the slow calls and reading them. The agent sends the key in the `Authorization` header and needs no cookie, form or `Origin` header. It can make the same reads as your replay page, the session download, and the analysis questions, and nothing else. It can't open pages, change or delete anything, create keys, or invite anyone. Inviting stays in the browser on purpose, so an agent can't add an account for itself. The audit log records its reads under your name, marked `(content key)`, for example `"identity": "maya (content key)"`. The key lasts 30 days; creating a new one, **Revoke**, a password reset, or removing the account ends it. Give the agent its own account if you want its reads listed separately from yours.

## Display preferences

Open the gear icon in the local app to change the theme, text size, time format, and initial session tab. Preferences are stored in your browser. The Settings page shows operators a read-only summary of basic server settings; it does not show the recording target or credentials.
