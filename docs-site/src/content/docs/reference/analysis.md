---
title: Analysis API, CLI and MCP
description: Find slow replies and tool errors in saved LiveKit sessions using the local API, CLI, or assistant tools.
---

The analysis API, command-line interface (CLI), and assistant tools read the same saved LiveKit evidence from your running Finchvox server.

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

1. Run `finchvox query slow.json` if you installed Finchvox locally. With the Docker quickstart, run the CLI inside the container and send the file over standard input:

   ```sh
   docker exec -i finchvox finchvox query - < slow.json
   ```

   In PowerShell, use `Get-Content -Raw slow.json | docker exec -i finchvox finchvox query -`. Read `total_count` for the number of matching sessions, including matches beyond the current page.
2. To work out how many sessions could be compared, repeat the query for the same window without `filters`. Add `"mode": "count"` and `"group_by": ["reply_timing_source"]`. The `span` and `livekit_session_report` groups had measurements; the `null` group did not. Report the result as, for example, “One of two measured sessions exceeded three seconds; one other session had no measurement.” If `index.revision` differs between the two responses, rerun both after capture settles.
3. Open `max_reply_trace_url` on the same Finchvox server. For example, append `/sessions/demo-a#trace?span=reply` to `http://localhost:3000`. To read the model, speech, or tool steps under that turn, run `finchvox span demo-a reply` with the returned `session_id` and `max_reply_span_id`. In Docker, prefix that command with `docker exec finchvox`. If the timing has no saved span link, report the timing without citing a step.

## Find a failed tool step

Use `examples.tool_errors` from the catalog or query the `spans` dataset for `category` equal to `"tool"` and `is_error` equal to `true`. Open the result’s `trace_url` on your Finchvox server for the exact failed step. A later retry may have succeeded.

## How to read results

| Dataset | One row represents | Time used by queries |
| --- | --- | --- |
| `sessions` | One saved trace archive. A LiveKit call can produce more than one trace. | Earliest recorded span start |
| `replies` | One recorded end-to-end reply measurement. A measured zero counts. | Reply span start or report message creation time |
| `spans` | One saved step, such as `llm_request` or `function_tool`. | Recorded span start |

Reply latency describes what the SDK measured rather than what the caller heard. Model, speech, and tool timings can overlap. A report measurement can link to a saved turn, but `turn.timings` contains only measurements recorded on the turn span itself.

For comparisons, use `service_name`, `service_version`, or `deployment_id`. Spans and replies measured on those spans use the emitting service’s labels. Report measurements have no service label. Sessions use labels from `agent_session`, or from the trace when the service and its labels can be identified without ambiguity.

Check `index` for missing timestamps and unreadable archives across all saved data. A reply without a timestamp still counts toward its session’s reply statistics, but it cannot match a `replies` time window. For missing results, see [Troubleshooting](../../guides/troubleshooting/#replay-works-but-analysis-results-are-missing).

## Operations

| HTTP on the local server | CLI | MCP |
| --- | --- | --- |
| `GET /api/v1/catalog` | `finchvox catalog` | `get_catalog` |
| `POST /api/v1/query` | `finchvox query slow.json` | `query` |
| `GET /api/v1/sessions/{session_id}/spans` | `finchvox spans demo-a` | `list_spans` |
| `GET /api/v1/sessions/{session_id}/spans/{span_id}` | `finchvox span demo-a reply` | `get_span` |

Use the catalog for the supported fields, filters, and examples. With the Docker quickstart, use `docker exec finchvox finchvox catalog`. For request and response definitions, open `/docs` or `/openapi.json` on your running Finchvox instance, normally [http://127.0.0.1:3000](http://127.0.0.1:3000). For a CLI installed on your machine, pass `--url` to query a different local port, for example `finchvox catalog --url http://127.0.0.1:3200`.

Queries are limited to 31 days and 200 rows or groups per page. When a result has a `next_cursor`, repeat the same query with that cursor. A `409` means the evidence changed; start again at page one.

## Connect an assistant

Model Context Protocol (MCP) lets an assistant discover and call the four operations as tools. Install Finchvox with the optional `mcp` extra. From a source checkout, configure the assistant to launch `uv run --extra mcp finchvox mcp` with that checkout as its working directory. If you installed Finchvox as a tool with the extra, launch `finchvox mcp` instead. The assistant talks to the subprocess over standard input and output. Start with `get_catalog`.

Try analyst clients with synthetic sessions. See [API access](../data-and-privacy/#api-access) for what a client that can reach the rest of the local server can read.

## Send a query from Python

Use the `slow.json` file from [Find and cite a slow reply](#find-and-cite-a-slow-reply). From the same directory, send it with Python’s standard HTTP client:

```python
import json
from pathlib import Path
from urllib.request import Request, urlopen

request = Request(
    "http://127.0.0.1:3000/api/v1/query",
    data=Path("slow.json").read_bytes(),
    headers={"Content-Type": "application/json"},
)
with urlopen(request, timeout=15) as response:
    result = json.load(response)
print(result["total_count"], result["rows"])
```
