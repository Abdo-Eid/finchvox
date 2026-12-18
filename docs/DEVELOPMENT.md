# Development guide

Finchvox targets LiveKit Agents. Pipecat is maintenance-only: existing workflows are kept working, but no new Pipecat-only features are planned. See [project rules](../AGENTS.md#focus-livekit-first).

See [Architecture](ARCHITECTURE.md) for how the server receives, stores, and replays a call.

## Environment

Python 3.12–3.14 is supported. Use `uv` to manage the environment.

Install the LiveKit development path:

```bash
uv sync --extra livekit --extra dev
```

`finchvox login` and `finchvox logout` need the `cli` extra (`keyring`), which is already pulled in by the `dev` extra. Without it they stop with a clear error; read commands still work with `FINCHVOX_API_KEY`.

Install Pipecat support too when working on the original processor integration:

```bash
uv sync --extra livekit --extra pipecat --extra dev
```

## Run the local server

```bash
uv run finchvox start --data-dir ./.finchvox-data
```

The default bind address is `127.0.0.1` over plain HTTP. A bind to any other address needs `access.origin` (and, unless that origin is loopback, HTTPS); see [accounts and HTTPS access](../docs-site/src/content/docs/reference/settings.md#accounts-and-https-access). For a Docker/network integration test, use a config file rather than `--host 0.0.0.0` alone.

The first start prints a one-time first-admin setup code. Open the UI, create the first admin, and issue an upload credential for the agent you are testing:

```text
http://127.0.0.1:3000
```

The same listener serves uploads under `/ingest`. There is no gRPC port. With Finchvox stopped, `uv run finchvox accounts issue-uploader dev --data-dir ./.finchvox-data` prints copy-ready settings once the data directory exists.

For automatic restarts, use `watchfiles` as a standalone development tool. Finchvox installs plain Uvicorn, which doesn't require it. `uv run --with watchfiles` adds the tool for this command. Python changes under `src/` restart the server; UI changes only need a browser refresh. Another port keeps it out of the way of a Docker Finchvox on 3000:

```bash
uv run --with watchfiles watchfiles --filter python "finchvox start --port 3200 --data-dir .finchvox-data" src
```

## Tests

Pull requests and pushes to `main` run Ruff and the standard Python suite, including the browser-script tests. Before publishing the Docker image, its smoke test also checks that the LiveKit SDK can redirect uploads to the image and that the collector attaches the recording to the right trace.

While working, run the tests for the part you're changing. For example, when fixing recording uploads:

```bash
uv run --locked --extra livekit --extra dev pytest -q tests/test_livekit_recording_upload.py
```

When the code change is ready, run the full suite. Keep both extras so pytest is installed and the tests that need the LiveKit SDK can run. `--locked` stops the command rather than updating `uv.lock` if it is out of date.

```bash
uv run --locked --extra livekit --extra dev pytest -q
```

The Pipecat processor tests (`tests/test_processor.py`) skip themselves when the `pipecat` extra is not installed, so this also works on the LiveKit-only setup. The Pipecat side of the server and UI is still checked on every run: `tests/test_pipecat_session.py` reads a synthetic Pipecat session (spans, logs and audio chunks) through the HTTP API, with no Pipecat install needed.

Because the processor tests are normally skipped, run them against the real Pipecat SDK before a release or a merge from upstream. This installs the `pipecat` extra into the environment (a few minutes the first time):

```bash
uv run --extra livekit --extra pipecat --extra dev pytest tests/test_processor.py tests/test_voice_sdk_compat.py tests/test_pipecat_session.py
```

It last passed against Pipecat 1.14.0.

Let [pytest create and rotate its own temporary folders](https://docs.pytest.org/en/stable/how-to/tmp_path.html#temporary-directory-location-and-retention). If you need those folders under the existing `Temp\opencode` directory on Windows, set this in the PowerShell session that will run the tests. Use the same pytest commands without `--basetemp`.

```powershell
$env:PYTEST_DEBUG_TEMPROOT = Join-Path $env:LOCALAPPDATA 'Temp\opencode'
```

If test runtime becomes a problem, add `--durations=10` to the full command once to see which tests take the most time.

Lint:

```bash
uv run ruff check src tests
```

Run `node --check` on each changed JavaScript file. For example:

```bash
node --check ui/js/conversation.js
```

### Run the recording suites against a real S3-compatible server

The store, delivery and end-to-end suites use moto's HTTP server by default. To repeat the real-provider check, start Chainguard's MinIO package in Docker. This pins the image used in the [verified run](DEVELOPER_NOTES.md#recording-storage):

```bash
docker run --rm --name finchvox-minio-check -p 127.0.0.1:9000:9000 \
  --tmpfs /data:rw,uid=65532,gid=65532 \
  -e MINIO_ROOT_USER=finchvox-test -e MINIO_ROOT_PASSWORD=finchvox-local-test-only \
  cgr.dev/chainguard/minio@sha256:1d62b9f15204c202bb495aab15a1ab9e07b436cb14a9b31fc2934efe36166bfe \
  server /data --address :9000
```

Once the server logs its API address, open a second terminal and create a fresh scratch bucket using the test credentials. The endpoint, bucket and credentials are read from the environment:

```bash
export FVOX_TEST_S3_ENDPOINT=http://127.0.0.1:9000
export FVOX_TEST_S3_BUCKET=recordings-test
export FVOX_TEST_S3_ACCESS_KEY=finchvox-test
export FVOX_TEST_S3_SECRET_KEY=finchvox-local-test-only
export FVOX_TEST_S3_REGION=us-east-1
uv run --locked --extra dev python -c "import os, boto3; boto3.client('s3', endpoint_url=os.environ['FVOX_TEST_S3_ENDPOINT'], aws_access_key_id=os.environ['FVOX_TEST_S3_ACCESS_KEY'], aws_secret_access_key=os.environ['FVOX_TEST_S3_SECRET_KEY'], region_name=os.environ['FVOX_TEST_S3_REGION']).create_bucket(Bucket=os.environ['FVOX_TEST_S3_BUCKET'])"
uv run --locked --extra livekit --extra dev pytest -q \
  tests/test_recording_store.py tests/test_recording_delivery.py \
  tests/test_duckdb_livekit.py tests/test_config.py
```

Setting `FVOX_TEST_S3_ENDPOINT` selects the real-provider path and requires the bucket and credential variables; the region defaults to `us-east-1`. The tests require a bucket that has never had versioning enabled and write under isolated prefixes. Use synthetic audio only. Stop the container with `docker stop finchvox-minio-check` to discard the scratch data. Record the provider version, setup, and outcome in [Developer Notes](DEVELOPER_NOTES.md#recording-storage).

Browser-script tests (Node.js; no npm install required). `uv run pytest` runs these too, through `tests/test_browser_scripts.py`, and skips them when Node.js is not installed:

```bash
node --test scripts/test_core_browser_dependencies.cjs scripts/test_preferences.cjs scripts/test_log_formatter.cjs scripts/test_session_detail.cjs
uv run pytest -q tests/test_browser_vendoring.py
```

The Node tests load the real vendored Alpine reactivity engine, verify asset hashes,
test player/chart integration through public-contract stubs, and test the saved
display preferences (`ui/js/preferences.js`), the inspector resizing and the log
message formatter (`ui/js/log_message_formatter.js`). Rendering, audio decoding, and browser
interaction still need the manual smoke checks below. That is on purpose: layout and
click-through checks stay manual, on a throwaway server, rather than in an automated browser suite.

Python compile check:

```bash
uv run python -m compileall -q src tests examples/livekit
```

The Docker configuration checks run with the normal suite. The opt-in smoke test builds and runs the image, checks the served UI, sends telemetry, verifies recording upload and download, and checks that saved data survives a restart. It takes about a minute:

```bash
FINCHVOX_DOCKER_TESTS=1 uv run --extra livekit --extra dev pytest tests/test_docker.py
```

In PowerShell, set `$env:FINCHVOX_DOCKER_TESTS = "1"` before running the `uv` command.

Lock file check, which confirms `uv.lock` still matches `pyproject.toml`:

```bash
uv lock --check
```

## Manual upload smoke test

With Finchvox running and an upload credential issued, check the credential without either voice framework:

```bash
curl -H "Authorization: Bearer $FINCHVOX_UPLOAD_TOKEN" http://127.0.0.1:3000/ingest/v1/whoami
```

It prints the deployment name. Any OpenTelemetry exporter that speaks OTLP/HTTP with protobuf can then send a trace: set `OTEL_EXPORTER_OTLP_ENDPOINT=http://127.0.0.1:3000/ingest/otlp`, `OTEL_EXPORTER_OTLP_PROTOCOL=http/protobuf`, and `OTEL_EXPORTER_OTLP_HEADERS=Authorization=Bearer%20<token>`.

For a realistic LiveKit session, follow the [runnable LiveKit example](../examples/livekit/README.md).

The automated tests and smoke checks above use local fixtures and synthetic sessions. They do not exercise a real LiveKit room or the speech, LLM and TTS providers, which need credentials and network access. Before a release, run the example against your own LiveKit deployment as an end-to-end check.

### Check account and upload access

`tests/test_shared_access.py` checks invites, browser and timing revocation, exact routes, two uploaders with overlapping trace and job IDs, ZIP import, retry after deletion, and reset of restored credentials. It uses a synthetic HTTPS origin with FastAPI's test client.

To exercise actual HTTPS and the SDK's trace, log, metrics, and multipart uploaders, run `tests/test_shared_sdk_tls.py` with `FINCHVOX_SHARED_SDK_TEST=1`, Docker, and ffmpeg. The test starts only temporary resources, uses a fresh CA and synthetic audio, and trusts the CA explicitly. For example, in PowerShell:

```powershell
$env:FINCHVOX_SHARED_SDK_TEST = '1'
uv run --locked --extra livekit --extra dev pytest -q tests/test_shared_sdk_tls.py
```

Set `FINCHVOX_SHARED_SDK_PYTHON` to the worker's Python executable to check the worker's installed SDK instead of the Finchvox environment. Before rollout, repeat with a completed synthetic room call, a collector outage and recovery, and requests from the operator's and teammate's actual environments. Record what arrived and whether each capture, replay, and analysis path behaved as intended.

## Local analysis release checks

- Build the wheel and Docker image from the same candidate and use a clean data directory for each. In a fresh wheel install, [import a synthetic session ZIP](../docs-site/src/content/docs/reference/data-and-privacy.md#move-or-remove-a-session). Compare HTTP and CLI answers, check that a citation opens the exact span, delete the session, then restart and verify it stays absent.
- Capture a full synthetic LiveKit room call with the image. Confirm the recording, transcript, trace, and logs belong to the same call. Open the exact span cited by an analysis query and play the recording in the browser. Run the [compatibility and Docker smoke tests](#tests) on the candidate.
- If discovery or timing behavior changes, rerun the slow-reply, failed-tool, and service-comparison queries against known synthetic results. Repeat the [mixed DuckDB load check](DEVELOPER_NOTES.md#unified-duckdb-capture-trial) when the storage or ingest path changes. Record the setup, acceptance criteria, result, and what would trigger another run.
- Verify the [offline restore procedure](../docs-site/src/content/docs/reference/data-and-privacy.md#restore-an-older-backup) against a backup taken before deleting a synthetic call. Check that the deleted call is absent from replay, audio, and analysis, that late uploads cannot recreate it, and that a different call still has the same recording bytes and exact citation.

## Publish the Docker image

The [Publish Finchvox image workflow](../.github/workflows/image.yml) runs for pushes to `main` and for release tags such as `v0.1.0`, and can also be started from the Actions tab on `main`. It builds Linux `amd64` and `arm64` images and smoke-tests each without rebuilding. After both pass, it publishes `sha-<commit>` to GitHub Container Registry. A push to `main` updates `main` if the tested commit is still at the head of the branch; a release tag publishes the version without the `v`, such as `0.1.0`. Push the release tag with each release, for example `git tag v0.1.0 && git push origin v0.1.0`.

If the package is private on its first publish, change **Visibility** to **Public** in the package settings. From a Docker client that is not signed in to the registry, run `docker pull ghcr.io/abdo-eid/finchvox:main`, then start the image and open the dashboard using the [Docker quickstart](../docs-site/src/content/docs/start/install.md).

## UI work

The session inspector is intentionally framework-aware rather than a generic OpenTelemetry viewer. The main files are:

```text
ui/sessions_list.html, ui/session_detail.html, ui/settings.html
ui/css/app.css               themes, layout and the responsive breakpoints
ui/css/local-utilities.css   the small set of utility classes the pages use
ui/images/icons.svg          line icons, used as <svg><use href="/images/icons.svg#play"/></svg>
ui/js/session_detail.js      the session page: loading, polling, keyboard, transcript feed
ui/js/audio_player.js        its waveform, playback, timeline labels and hover marker
ui/js/trace_view.js          its trace tree, span inspector and span formatting
ui/js/conversation.js, logs_view.js, metrics_view.js, environment_view.js
ui/js/sessions_list.js, preferences.js, settings.js, time-utils.js
ui/js/sign-in.js, connect.js the account pages' scripts (copy buttons, confirmations)
src/finchvox/templates/      the account pages (sign-in, setup, Team, connect, assistant access)
```

The session page is one Alpine component, `sessionDetailApp()`. Each `ui/js/*_view.js`, `audio_player.js` and `trace_view.js` file returns a "mixin", an object of state and methods that `session_detail.js` spreads into that component, so they share `this`. A new script must also be added to `session_detail.html` before `session_detail.js`, and to the Node tests in `scripts/` that load the page's sources.

The account pages are Jinja2 templates rendered by `src/finchvox/shared_routes.py`, with autoescape on: write values as `{{ name }}` and never mark user input as safe. They load only scripts from this origin (the page's security policy blocks inline scripts), so behaviour goes in `ui/js/connect.js` or `ui/js/sign-in.js`.

The important interaction invariant is **one shared session clock**. Audio, transcript rows, trace bars, log rows, error markers, tools, and handoffs should all seek/highlight against the same session-relative time.

The page has no build step, and `local-utilities.css` is hand-written, not generated: a utility class you add to the HTML must also be defined there.

When upgrading `livekit-agents`, run the full suite. `tests/test_livekit_observability_url.py` drives the installed SDK's own uploaders (its OTLP exporters and session-recording upload) against a running Finchvox. LiveKit does not document that upload path, so this test is how a changed format shows up.

When changing LiveKit span normalization, add or update tests in `tests/test_adapters.py` and the `test_livekit_*` files. The adapter follows the span and attribute names of LiveKit Agents 1.8.9 and newer; check new names against the installed SDK source rather than adding names from older releases.

If Finchvox is running in Docker, rebuild it (`docker compose up -d --build`) to see UI or code changes there; the container serves the copy built into the image.

### Themes, text size and preferences

- **Colours** that differ between themes are CSS variables at the top of `ui/css/app.css`. The Insights values are in `:root`, and Classic overrides them in `:root[data-palette="classic"]`. A new themed colour needs a variable with a value in both. Neutral white-on-dark shades are written directly, since every theme is dark.
- **Canvas drawings** cannot use CSS: the waveform and Metrics charts read the variables through `FinchvoxPreferences.cssToken()`, and are redrawn when the theme changes (`applyPreferences` in `session_detail.js`). Chart colours must be `#rrggbb`, because the chart fill adds an alpha suffix.
- **Font sizes** are written as `calc(13px * var(--text-scale))`, so the text-size setting scales them. A plain `px` size will not follow the setting.
- **Preferences** live in the browser (`localStorage`). They are loaded by `ui/js/preferences.js`, which every page includes in `<head>` before its stylesheet, so the theme applies before the page is drawn. The settings page is `ui/settings.html` with `ui/js/settings.js`. Server settings are shown read-only from `GET /api/settings/server` (`src/finchvox/server_info.py`). Do not make them writable without adding authentication, because any website could send that request to a local Finchvox.

### Vendored browser libraries

The UI uses **Alpine.js 3.17.5**, **WaveSurfer.js 8.0.3**, and **Chart.js 4.6.1**.
Assets are served locally from `ui/lib`; there is no frontend build step, runtime
CDN requirement, or htmx dependency.

Exact sources, archive integrity, distribution payload hashes, and license sources
are pinned in `ui/lib/vendor-manifest.json`. Reproduce or verify them with:

```bash
uv run python scripts/vendor_browser_dependencies.py
uv run python scripts/vendor_browser_dependencies.py --check
```

These maintenance commands require network access. `--check` never writes files.
The updater verifies all sources before writing assets and `THIRD_PARTY_LICENSES.txt`,
and preserves upstream payloads byte-for-byte after a provenance banner. To update a
version, review its official release/migration notes, independently verify the new
archive integrity and payload hashes, and update the manifest and any embedded
dependency license sources before regenerating. Embedded dependency versions must
come from the released bundle, not just dependency ranges in npm metadata.

Keep native player/chart objects outside Alpine's proxies. Use the shallow-frozen
holders and `getAudioPlayer()` method; a JavaScript getter returning the player is
re-proxied by Alpine. Destroyed WaveSurfer 8 instances must never be reused. Catch
load/playback rejections and release events/charts during teardown.

### Browser smoke checklist

Use disposable/synthetic sessions rather than modifying real recordings. After a
library upgrade, load fresh assets (disable the browser cache or hard-refresh), then:

- Open the sessions list and toggle the import panel; check initialization happens once.
- Decode a stereo recording; check both channels, play/pause, waveform/keyboard seeks,
  seeking to zero, and transcript/trace/log clock alignment.
- Switch inspector tabs; render STT, LLM, TTS and turn-latency charts, hover points,
  select their spans, and verify audio seeking.
- Destroy/recreate the player and charts; reload audio twice rapidly to exercise
  cancellation. Check no duplicate hover/keyboard listeners or reused destroyed objects.
- Exercise retained-page (`pagehide.persisted`) pause and final teardown separately.
- Open a session without audio: the fallback should appear and the rest of the
  inspector remain usable. Its handled audio 404 is expected, not an uncaught failure.
- Inspect browser errors/console and server logs. Passing stub tests alone does not
  validate actual audio or canvas rendering; test other target browsers separately.

## Test fixtures and screenshots

The README and docs homepage share the Sessions, Transcript, and Trace screenshots in [`docs-site/src/assets/`](../docs-site/src/assets/). These captures predate the latest UI refresh. When replacing them, use a synthetic session: the repository is public, and replay screenshots show transcripts and tool payloads.
