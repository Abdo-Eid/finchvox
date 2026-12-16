---
title: Analysis API and CLI
description: Find slow replies and tool errors in saved LiveKit sessions using the local API or CLI.
---

The command-line interface (CLI) uses the same versioned `/api/v1` analysis API that scripts can call. For example, `finchvox query slow.json` sends the question to `POST /api/v1/query`. That request reads saved evidence; it doesn't change saved calls. Browser replay and voice-agent uploads (`/ingest`) use separate routes and credentials.

## Find and cite a slow reply

To find saved sessions with a measured reply over three seconds, save this example as `slow.json`. Change the timestamps to your test window. The start is inclusive and the end is exclusive.

```json
{
  "dataset": "sessions",
  "from": "2026-12-08T09:00:00Z",
  "to": "2026-12-08T10:00:00Z",
  "filters": [{"field": "max_reply_latency_ms", "op": "gt", "value": 3000}]
}
```

1. Sign the CLI in once (see [timing access](#timing-access)), then run `finchvox query slow.json` if you installed Finchvox locally. With the Docker quickstart, run the CLI inside the container with a [script timing credential](#timing-access) and send the file over standard input:

   ```sh
   docker exec -i -e FINCHVOX_TIMING_TOKEN=<credential> finchvox finchvox query - < slow.json
   ```

   In PowerShell, use `Get-Content -Raw slow.json | docker exec -i -e FINCHVOX_TIMING_TOKEN=<credential> finchvox finchvox query -`. Read `total_count` for the number of matching sessions, including matches beyond the current page.
2. To work out how many sessions could be compared, repeat the query for the same window without `filters`. Add `"mode": "count"` and `"group_by": ["reply_timing_source"]`. The `span` and `livekit_session_report` groups had measurements; the `null` group did not. Report the result as, for example, “One of two measured sessions exceeded three seconds; one other session had no measurement.” If `index.revision` differs between the two responses, rerun both after capture settles.
3. Open `max_reply_trace_url` on the same Finchvox server, signed in. For example, append `/sessions/demo-a#trace?span=reply` to `http://127.0.0.1:3000`. To read the model, speech, or tool steps under that turn, run `finchvox span demo-a reply` with the returned `session_id` and `max_reply_span_id`. In Docker, prefix that command with `docker exec finchvox`. If the timing has no saved span link, report the timing without citing a step.

For a small window, use `examples.reply_overview` from the catalog. If there is no `next_cursor`, one page has the measured, missing, and slow sessions. Read only the slowest cited turn to see its model and speech timings.

### Replies LiveKit didn't time

LiveKit doesn't time a reply that restarted because the caller kept talking, and those are often the slowest replies. `max_reply_latency_ms` only covers measured replies, so a slow restart doesn't show there. Each session row says how complete its timings are: `heard_reply_count` is the number of replies the caller heard in full, and `timed_reply_count` is how many of those LiveKit timed. For the untimed ones, Finchvox estimates the wait from the session report: the agent's speech start minus the caller's last speech stop since the previous reply. That's the same estimate as the hollow points on the replay chart. To find sessions with a slow untimed reply, repeat the query with `max_estimated_reply_latency_ms` in place of `max_reply_latency_ms` (`examples.slow_untimed_replies`). Report an estimate as an estimate, for example: "LiveKit timed 13 of 17 replies, the slowest at 2.8 s; one untimed reply took about 4.9 s by the speech times."

`measured_reply_count` counts every LiveKit timing, which can include a reply that was cut off after it started playing. That's why it can be larger than `timed_reply_count`. In the `replies` dataset, estimates are rows with `source` set to `estimate`. Filter on `source` `ne` `estimate` to count measurements only.

## Find a failed tool step

Use `examples.tool_errors` from the catalog or query the `spans` dataset for `category` equal to `"tool"` and `is_error` equal to `true`. Open the result’s `trace_url` on your Finchvox server for the exact failed step. For a small window, `examples.tool_context` can show failed steps, their parent steps, and later attempts in one page. A later attempt without an error flag can suggest a retry.

## How to read results

| Dataset | One row represents | Time used by queries |
| --- | --- | --- |
| `sessions` | One saved trace archive. A LiveKit call can produce more than one trace. | Earliest recorded span start |
| `replies` | One end-to-end reply timing: a LiveKit measurement (a measured zero counts) or, with `source` `estimate`, an estimate for a reply LiveKit didn't time. | Reply span start or report message creation time |
| `spans` | One saved step, such as `llm_request` or `function_tool`. | Recorded span start |

Reply latency describes what the SDK measured rather than what the caller heard. Model, speech, and tool timings can overlap. A report measurement can link to a saved turn, but `turn.timings` contains only measurements recorded on the turn span itself.

For comparisons, use `service_name`, `service_version`, or `deployment_id`. Spans and replies measured on those spans use the emitting service’s labels. Report measurements and estimates have no service label. Sessions use labels from `agent_session`, or from the trace when the service and its labels can be identified without ambiguity.

Check `index` for counts of saved sessions, replies, and spans without the timestamps the query needs. A reply without a timestamp still counts toward its session’s reply statistics, but it cannot match a `replies` time window. For missing results, see [Troubleshooting](../../guides/troubleshooting/#replay-works-but-analysis-results-are-missing).

## Operations

| HTTP on the local server | CLI |
| --- | --- |
| `GET /api/v1/catalog` | `finchvox catalog` |
| `POST /api/v1/query` | `finchvox query slow.json` |
| `GET /api/v1/sessions/{session_id}/spans` | `finchvox spans demo-a` |
| `GET /api/v1/sessions/{session_id}/spans/{span_id}` | `finchvox span demo-a reply` |

Use the catalog for the supported fields, filters, and examples. With the Docker quickstart, use `docker exec -e FINCHVOX_TIMING_TOKEN=<credential> finchvox finchvox catalog`. For request and response definitions, open [`/openapi.json`](http://127.0.0.1:3000/openapi.json) in a signed-in browser (the Sessions page links to it as **API reference (JSON)**). Swagger (`/docs`) and ReDoc are off. For a CLI installed on your machine, pass `--url` to query a different address, for example `finchvox catalog --url http://127.0.0.1:3200`.

Queries are limited to 31 days and 200 rows or groups per page. When a result has a `next_cursor`, repeat the same query with that cursor. A `409` means the evidence changed; start again at page one.

See [API access](../data-and-privacy/#api-access) for what a client that can reach the local server can read.

## Timing access

Analysis reads need a timing credential, even on `127.0.0.1`. Sign in with the bundled CLI (the address is HTTPS, or loopback HTTP):

```sh
finchvox login --url http://127.0.0.1:3000
finchvox query slow.json --url http://127.0.0.1:3000
finchvox logout --url http://127.0.0.1:3000
```

For a network instance, use its HTTPS origin, for example `https://127.0.0.1:3443`. The browser asks you to allow timing access, then hands a one-time code to the CLI on the same computer. The CLI stores its own credential in the OS credential store for that origin, which needs the CLI extra: install `finchvox[cli]` (the server and its container image leave it out). Scripts can skip sign-in and set `FINCHVOX_TIMING_TOKEN` instead. The credential expires after 30 days. Logout revokes that device's CLI credential and keeps the browser signed in. Pass `--ca-file /path/to/company-ca.pem` on each command if your Python environment does not trust the issuing certificate.

For unattended scripts, use **Settings → Script and agent access** in a signed-in browser and choose **Create timing key**. Supply the credential as an `Authorization: Bearer …` header or give it to the bundled CLI through `FINCHVOX_TIMING_TOKEN`. Creating a replacement or pressing **Revoke** invalidates the previous one. An AI agent that also needs transcripts and audio uses a [content key](../settings/#let-an-ai-agent-read-calls) from the same page instead. Use HTTPS when the address is not loopback. A timing credential can read the four versioned analysis operations; evidence links open under a separate browser session. It cannot fetch recordings, raw traces, transcripts, tool payloads, or archives.

## Send a query from Python

Use the `slow.json` file from [Find and cite a slow reply](#find-and-cite-a-slow-reply) and a script timing credential (the value below is invented). From the same directory, send it with Python’s standard HTTP client:

```python
import json
from pathlib import Path
from urllib.request import Request, urlopen

request = Request(
    "http://127.0.0.1:3000/api/v1/query",
    data=Path("slow.json").read_bytes(),
    headers={
        "Content-Type": "application/json",
        "Authorization": "Bearer q7Wm2ZkP9xT4vN1cRb8LdF3sHyU6eAoJgXiK0tMnVzE",
    },
)
with urlopen(request, timeout=15) as response:
    result = json.load(response)
print(result["total_count"], result["rows"])
```
