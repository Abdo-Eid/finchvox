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

Explicit CLI flags override environment variables, which override YAML and then built-in defaults. The retained flags are `--host`, `--port`, `--grpc-port`, `--data-dir`, and `--max-upload-mb`. Use `FINCHVOX_` and double underscores between sections and field names in environment variables: for example, `FINCHVOX_SERVER__HTTP_PORT=8181` or `FINCHVOX_RECORDING_STORE__S3__ALLOW_HTTP=false`. Both inspection commands accept the same overrides as `start`.

Relative `data_dir` paths in YAML are relative to the YAML file. Relative paths supplied by a flag or environment variable are relative to the working directory. `~` expands to your home directory. Use `true` and `false` for booleans and unquoted integers for numeric settings. Unknown fields and duplicate YAML keys are errors.

`config show` prints effective settings and the source of each setting in JSON. It redacts the S3 endpoint, bucket, and prefix. Both commands work offline: they do not read DuckDB or check that a recording store is reachable or belongs to the database. Start Finchvox to check those things.

When changing a listener port, update the agent endpoint too. With Docker, [published host ports](../../examples/docker/#compose-settings) are configured separately.

## Configuration reference

This example lists all settings and their defaults. The ranges in comments are inclusive. All durations use whole seconds.

```yaml
version: 1                          # optional; only version 1 is supported
server:
  host: 127.0.0.1                   # bind address for HTTP and gRPC
  http_port: 3000                   # 1–65535; must differ from grpc_port
  grpc_port: 4317                   # 1–65535
  data_dir: ~/.finchvox             # DuckDB, local recordings, and upload staging
  shutdown_grace_seconds: 5        # 1–300; CLI process shutdown deadline after a stop signal
collector:
  max_upload_mb: 1024              # 1–4096 MiB; UI ZIP request limit
  max_workers: 10                  # 1–64; gRPC worker threads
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
```

The pending upload check interval cannot exceed the maximum age. Lowering the maximum age can expire unmatched uploads already on disk. Raising the pending upload limit can increase disk use. The check interval is a fallback; new traces can wake the attachment worker sooner.

On a stop signal, `finchvox start` gives HTTP, gRPC, and background work up to `shutdown_grace_seconds` to finish. If a storage call is still blocked at the deadline, the process exits with status `1`. Finchvox retries unfinished recording cleanup from its saved records on restart. An S3 upload whose outcome is unknown [stays pending until the provider confirms it cannot finish](../data-and-privacy/#resolve-a-pending-s3-deletion).

The ZIP import also caps total expanded size at 10× the request limit and the combined JSON and JSONL size at ¼ of the limit. Agent upload limits are separate. `stream_min_chunk_kib` sets the minimum size of a chunk returned by obstore, except for the final chunk. Chunks can be larger than the minimum; this setting does not cap memory use.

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

## Display preferences

Open the gear icon in the local app to change the theme, text size, time format, and initial session tab. Preferences are stored in your browser. The Settings page shows a read-only summary of basic server settings; it does not show the recording target or credentials.
