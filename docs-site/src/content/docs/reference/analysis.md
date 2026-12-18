---
title: Analysis API reference
description: The stable /api/v1 routes, the access each needs, how to read a question's answer, the limits, and how to sign in the CLI or use a script key.
---

The command-line interface (CLI), scripts and assistants all use the same versioned `/api/v1` API. For example, `finchvox query question.json` sends the question to `POST /api/v1/query`. These reads never change saved calls. Browser replay and voice-agent uploads (`/ingest`) use separate routes and credentials.

For worked examples, see [Ask questions across calls](../../guides/ask-across-calls/) and [Read one call](../../guides/read-a-call/).

## Keys

Every read needs one of two kinds of access, even on `127.0.0.1`:

- **Numbers only** reads timings, counts, models, tool names and errors. A Numbers only key, the [CLI sign-in](#sign-in-the-cli-or-use-a-script-key) and a signed-in browser all give it.
- **Everything** also reads a call's transcript, exchanges, audio and instruction excerpts. An Everything key and a signed-in browser give it.

Create keys in **Settings → Connect an assistant**. To use them from Claude Code, OpenCode or ChatGPT desktop, see [Connect an assistant](../../guides/connect-an-assistant/).

## Operations

These routes are the stable API. Fields can be added in a later release, but these won't change their meaning or disappear without a breaking-change note.

| Route | Returns | Access | CLI |
| --- | --- | --- | --- |
| `GET /api/v1/catalog` | Datasets, fields, the calculations each allows, and example questions. `?dataset=turns` shows one. | Numbers only | `finchvox catalog` |
| `POST /api/v1/query` | Rows, or groups with metrics and coverage. | Numbers only (a browser only from the same origin) | `finchvox query question.json` |
| `GET /api/v1/sessions/{session_id}/spans` | A page of one call's saved steps with their timings. | Numbers only | `finchvox spans demo-a` |
| `GET /api/v1/sessions/{session_id}/spans/{span_id}` | One step's timings and up to 50 model, speech or tool steps under it. | Numbers only | `finchvox span demo-a reply` |
| `GET /api/v1/sessions/{session_id}/summary` | Duration, release, labels, models, reply counts and slowest reply. | Numbers only; Everything adds instruction excerpts | — |
| `GET /api/v1/sessions/{session_id}/transcript` | One line per turn, with its times in the recording. | Everything | — |
| `GET /api/v1/sessions/{session_id}/exchanges` | Each caller turn with the replies, drafts, tools and timing behind it. | Everything | — |
| `GET /api/v1/sessions/{session_id}/audio` | The finished recording. | Everything | — |

Everything reads are audited. To list calls, ask `POST /api/v1/query` on the `calls` dataset; it pages with a cursor. `/mcp` takes assistant keys only. The routes under `/api/sessions/` serve the replay page and can change in any release.

For request and response definitions, open [`/openapi.json`](http://127.0.0.1:3000/openapi.json) in a signed-in browser (the Sessions page links to it as **API reference (JSON)**). Swagger (`/docs`) and ReDoc are off. With the Docker quickstart, run the CLI as `docker exec -e FINCHVOX_API_KEY=<key> finchvox finchvox catalog`. For a CLI installed on your machine, pass `--url` to query a different address, for example `finchvox catalog --url http://127.0.0.1:3200`.

## How to read results

| Dataset | One row represents |
| --- | --- |
| `calls` | One call: its conversation trace together with any related trace, such as the separate shutdown trace LiveKit 1.9 sends. |
| `turns` | One caller or agent turn, including agent turns that never spoke, or a reply timing from the report that LiveKit couldn't link to a turn. |
| `spans` | One saved step, such as `llm_request` or `function_tool`. |
| `measurements` | One `finchvox.measurement` event the agent [recorded](../../guides/label-and-measure/#count-what-your-agent-confirms), with the span it was recorded in. |

- **Time window.** Every dataset selects rows whose call started in the window (`call_start` on turns, spans and measurements, `start_time` on calls). A call and all of its rows land in the same window, even a timing or measurement recorded after the window ended. The result repeats the requested bounds in `period`.
- **Coverage.** Every answer with metrics reports `calls_active`, the calls that started in the window, and `calls_with_rows`, the calls with at least one matching row. Grouped only by `service_name`, `service_version`, `deployment_id` or [`labels.<key>`](../../guides/label-and-measure/#label-calls), each group gets its own `calls_active`, using the call's labels; a turn or span carries its own emitting service, which can differ. A group's `calls_active` is `null` when the calls don't carry its value, for example a label set only on a measurement. Otherwise `calls_active` is given once for the whole answer.
- **Metrics.** `count` counts rows, or with a field, rows that have a value. `count_distinct` works on `call_id`, `session_id` and a measurement's `business_id`; `call_id` and `business_id` allow nothing else. `sum`, `avg`, `min` and `max` work on numbers; `min` and `max` also work on timestamps. `p50`, `p90`, `p95` and `p99` return an actual value from the rows (DuckDB's `quantile_disc`), so a percentile is a reply you could open. `share` gives the fraction of rows that meet a condition, out of the rows that have a value; with `is_null` or `not_null` it is out of every row. `slowest` and `fastest` return up to five rows with the highest or lowest value, with links and a fixed order for ties.
- **Totals.** With `totals: true`, the answer also holds every metric over all groups together, read in the same snapshot as the groups.
- **How many rows had a value.** Sums, averages, minimums, maximums and percentiles have `value`, `measured` and `of`. `measured` counts rows with a value in the selected field, including estimates if it's an estimate field. If no row has a value, `value` is `null`. Each group and the totals have a `warnings` list. A warning can mean the group has fewer than 20 rows, or that an individual result uses fewer than 20 rows.
- **Measured and estimated.** `reply_latency_ms` is LiveKit's timing; `reply_latency_source` says whether it was recorded on the turn span or taken from the session report. Estimates are only ever in `estimated_reply_latency_ms`. Reply latency describes what the SDK measured rather than what the caller heard.
- **Labels.** For comparisons, use `service_name`, `service_version`, `deployment_id`, or your own labels as `labels.<key>` (see [Label calls](../../guides/label-and-measure/#label-calls)). Turns and spans carry the labels of the service that emitted them; calls carry their conversation trace's.
- **Stage timings.** `transcription_delay_ms`, `end_of_turn_delay_ms`, `turn_hook_ms` and `queue_wait_ms` are stored once per turn, on the caller's turn, because LiveKit copies them onto the agent turn that answers.

The catalog's `index` counts saved traces, turns, and spans without the timestamps a window needs, the measurement events it skipped, and the labels it dropped. For missing results, see [Troubleshooting](../../guides/troubleshooting/#replay-works-but-analysis-results-are-missing).

## Limits

Questions are limited to a 31-day window, 200 rows or groups per page, and eight metrics. Each question runs on its own reader with a 10-second limit, so a heavy one can't slow uploads; a question stopped at the limit answers `422` and asks for a shorter window, more filters, or fewer groupings. When a result has a `next_cursor`, repeat the same question with that cursor. A `409` means the evidence changed; start again at page one.

Questions and reads of a call share one work limit across HTTP and assistants: two at a time per account and four per server, so uploads from voice agents keep running. A busy server answers `429` and asks to retry in a few seconds.

## Errors

An error answers with `detail`, a message for people, and `code`, which a program should check instead of the message:

| Status | `code` | Meaning |
| --- | --- | --- |
| `400` | `invalid_question` | A field, operator, metric or value the catalog doesn't allow, or a cursor from another question. The message can suggest the right name. |
| `404` | `not_found` | No saved call or step with that ID. |
| `409` | `evidence_changed` | Calls changed while you paged; start again at page one. |
| `422` | `invalid_request` | The request isn't valid JSON for this route; `detail` lists what's wrong. |
| `422` | `query_too_slow` | The question ran past the time limit. Ask a smaller one; sending the same question again won't help. |
| `429` | `busy` | The server is busy; retry after the `Retry-After` seconds. |
| `503` | `analysis_unavailable` | Analysis storage is briefly unavailable; retry shortly. |

Before a request reaches these routes, a missing, wrong or revoked key answers `401`, and a valid key without access answers `403`, such as a Numbers only key asking for a transcript.

See [API access](../data-and-privacy/#api-access) for what a client that can reach the local server can read.

## Sign in the CLI or use a script key

Sign in with the bundled CLI (the address is HTTPS, or loopback HTTP):

```sh
finchvox login --url http://127.0.0.1:3000
finchvox query question.json --url http://127.0.0.1:3000
finchvox logout --url http://127.0.0.1:3000
```

For a network instance, use its HTTPS origin, for example `https://127.0.0.1:3443`. The browser asks you to **Allow timing access**, which gives the CLI Numbers only access, then hands a one-time code to the CLI on the same computer. The CLI stores its own credential in the OS credential store for that origin, which needs the CLI extra: install `finchvox[cli]` (the server and its container image leave it out). The credential expires after 30 days. Logout revokes that device's CLI credential and keeps the browser signed in. Pass `--ca-file /path/to/company-ca.pem` on each command if your Python environment does not trust the issuing certificate.

Scripts can skip sign-in. Open **Settings → Connect an assistant**, choose **Numbers only**, and select **A script or another program**. Send the key as an `Authorization: Bearer …` header, or give it to the bundled CLI through `FINCHVOX_API_KEY`. **Revoke** invalidates only the selected key. Use HTTPS when the address is not loopback. Replay links in the answers open under your own browser sign-in. Choose [Everything](../../guides/connect-an-assistant/#choose-what-it-can-read) only for a client that needs the transcript or audio. For a notebook, see [Analyse calls in a notebook](../../guides/ask-across-calls/#analyse-calls-in-a-notebook).
