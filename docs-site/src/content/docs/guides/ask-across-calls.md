---
title: Ask questions across calls
description: Compare reply times between releases, find and cite slow replies or failed tools, count tokens by model, and analyse saved calls in a Python notebook.
---

A question picks rows from your saved calls, such as every agent reply in the last hour, and optionally groups and measures them, such as the 95th percentile reply time per release. Nothing is set up in advance: you choose the rows, the calculations and the grouping when you ask. Every answer says how many calls it covers and links to the exact steps, so you can open them in replay.

You can ask from the command line (`finchvox query`), a script, a [notebook](#analyse-calls-in-a-notebook) or an [assistant](../connect-an-assistant/). All of them send the same JSON question to `POST /api/v1/query` with [Numbers only access](../../reference/analysis/#keys). The catalog (`finchvox catalog`) lists every field and the calculations each one allows, with ready-made examples. To compare prompt versions or count bookings, first have the agent [label and measure its calls](../label-and-measure/).

## Ask a question across calls

To compare reply times between two releases, save this as `question.json` and change the timestamps to your window. The start is inclusive and the end is exclusive.

```json
{
  "dataset": "turns",
  "from": "2026-12-08T09:00:00Z",
  "to": "2026-12-08T10:00:00Z",
  "filters": [
    {"field": "role", "op": "eq", "value": "agent"},
    {"field": "status", "op": "eq", "value": "spoken"},
    {"field": "has_text", "op": "eq", "value": true},
    {"field": "after_caller_spoke", "op": "eq", "value": true}
  ],
  "group_by": ["service_version"],
  "totals": true,
  "metrics": [
    {"function": "count", "name": "heard_replies"},
    {"function": "share", "field": "reply_latency_ms", "op": "not_null", "name": "timed"},
    {"function": "p95", "field": "reply_latency_ms"},
    {"function": "share", "field": "reply_latency_ms", "op": "gt", "value": 3000, "name": "over_3s"},
    {"function": "slowest", "field": "reply_latency_ms"}
  ]
}
```

The filters select the replies the caller heard in full after first speaking, which is how replay counts them. Each group holds every metric, the number of rows, and the calls they came from. An answer looks like this (values invented, links shortened):

```json
{
  "groups": [{
    "values": {"service_version": "r42"},
    "row_count": 88,
    "metrics": {
      "heard_replies": 88,
      "timed": {"share": 0.84, "matching": 74, "of": 88},
      "p95_reply_latency_ms": {"value": 2910, "measured": 74, "of": 88},
      "over_3s": {"share": 0.14, "matching": 10, "of": 74},
      "slowest_reply_latency_ms": [{"session_id": "s-31", "span_id": "a4", "value": 4874, "url": "/sessions/s-31#trace?span=a4"}]
    },
    "coverage": {"calls_with_rows": 22, "calls_active": 24},
    "warnings": []
  }],
  "totals": {"...": "the same metrics over every group"},
  "coverage": {"calls_active": 49, "calls_with_rows": 46},
  "period": {"from": "2026-12-08T09:00:00Z", "to": "2026-12-08T10:00:00Z"}
}
```

`coverage` says how many calls the numbers came from: `calls_with_rows` of the `calls_active` that started in the window. Report the numbers with it, for example: "On r42, LiveKit timed 74 of 88 heard replies in 22 of 24 calls; 14% of those took over 3 s, at a 95th percentile of 2.9 s." This question is `examples.reply_time_by_release` in the catalog. [How to read results](../../reference/analysis/#how-to-read-results) explains every part of an answer.

## Find and cite a slow reply

Each `slowest` entry links to its turn. You can also list the replies themselves: leave out `metrics` and sort the rows. Save this as `slow.json`:

```json
{"dataset": "turns", "from": "2026-12-08T09:00:00Z", "to": "2026-12-08T10:00:00Z",
 "filters": [{"field": "reply_latency_ms", "op": "gt", "value": 3000}],
 "sort": {"field": "reply_latency_ms", "direction": "desc"}}
```

1. Send the question. If you installed Finchvox locally, [sign the CLI in](../../reference/analysis/#sign-in-the-cli-or-use-a-script-key) once and run `finchvox query slow.json`. With the Docker quickstart, run the CLI inside the container with a Numbers only key and send the file over standard input:

   ```sh
   docker exec -i -e FINCHVOX_API_KEY=<key> finchvox finchvox query - < slow.json
   ```

   In PowerShell:

   ```powershell
   Get-Content -Raw slow.json | docker exec -i -e FINCHVOX_API_KEY=<key> finchvox finchvox query -
   ```

   Read `total_count` for the number of matching rows, including rows beyond the current page.
2. Open a row's `trace_url` on the same Finchvox server, signed in. For example, append `/sessions/demo-a#trace?span=reply` to `http://127.0.0.1:3000`.
3. To read the model, speech, or tool steps under that turn, run `finchvox span demo-a reply` with the row's `session_id` and `span_id`. The answer also gives the turn's timings: the reply time and where it came from, any estimate, and the stage timings recorded on that turn. In Docker, prefix the command with `docker exec finchvox`.

To hear what happened, [read the call](../read-a-call/). To rank calls rather than replies, group by `session_id` and sort by a metric, for example `examples.calls_with_most_slow_replies`. Grouping by `session_id` makes one group per saved trace (for turns, the call's conversation trace), so it needs `sort` by a metric and a `limit` of at most 50.

### Replies LiveKit didn't time

LiveKit doesn't time a reply that restarted because the caller kept talking, and those are often the slowest. In `turns`, such a reply has an empty `reply_latency_ms`, never zero, so the `timed` share above shows how complete the timings are. For an untimed reply, Finchvox estimates the wait from the session report: the agent's speech start minus the caller's last speech stop since the previous reply. That's the same estimate as the hollow points on the replay chart, and it is stored separately in `estimated_reply_latency_ms`. `examples.untimed_replies` counts the untimed replies and gives the largest estimate and the slowest examples. Report an estimate as an estimate, for example: "LiveKit timed 13 of 17 replies, the slowest at 2.8 s; one untimed reply took about 4.9 s by the speech times."

A reply cut off after it started playing can still carry LiveKit's timing; its `status` is `partly_played`, so it is outside the heard-replies filter above.

## Find a failed tool step

Use `examples.tool_errors` from the catalog or ask `spans` for `category` equal to `"tool"` and `is_error` equal to `true`. Open the result's `trace_url` on your Finchvox server for the exact failed step. `examples.tool_outcomes_by_name` counts successes and failures for each tool. A retry shows as one failure and one success. A tool reporting success isn't proof of a business outcome, such as an order the till actually took; only the system that owns that outcome can confirm it, and the agent can [record it as a measurement](../label-and-measure/#count-what-your-agent-confirms). For a small window, `examples.tool_context` can show failed steps, their parent steps, and later attempts in one page.

## Model usage

`spans` keeps the model and token counts LiveKit records on each request: `provider`, `request_model`, `response_model`, `input_tokens`, `output_tokens` and `finish_reason`. `examples.tokens_by_model` sums the tokens for each model and release. Speech-to-text and text-to-speech requests carry their model names too, so filter on `category` to compare one kind at a time.

## Analyse calls in a notebook

In a Python notebook you can turn answers into tables to sort, filter and chart. You need [pandas](https://pandas.pydata.org/) and a key from **Settings → Connect an assistant** with **A script or another program** as the client. Use **Numbers only**, or **Everything** to read transcripts too.

Keep the key out of the notebook, which you may share or commit. Put it in a `.env` file next to the notebook, and add `.env` to your `.gitignore`:

```ini
FINCHVOX_API_KEY=<your key>
FINCHVOX_URL=http://127.0.0.1:3000
```

Paste these two helpers into the first cell; it reads the `.env` file. `call` sends one request and waits when the server is busy (`429`). `ask` returns every row or group of a question, following `next_cursor` across pages and starting again if calls change while it reads (`409`). An error shows Finchvox's explanation, such as a suggested field name.

```python
import json, os, time
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import Request, urlopen

if Path(".env").exists():
    for line in Path(".env").read_text().splitlines():
        if "=" in line and not line.startswith("#"):
            name, value = line.split("=", 1)
            os.environ.setdefault(name.strip(), value.strip().strip("\"'"))
FINCHVOX = os.environ.get("FINCHVOX_URL", "http://127.0.0.1:3000")
KEY = os.environ["FINCHVOX_API_KEY"]


def call(path, body=None):
    """GET a Finchvox API route, or POST a question to it."""
    request = Request(FINCHVOX + path, data=None if body is None else json.dumps(body).encode(),
                      headers={"Authorization": f"Bearer {KEY}", "Content-Type": "application/json"})
    for wait in (1, 2, 4, 8, None):
        try:
            with urlopen(request, timeout=30) as response:
                return json.load(response)
        except HTTPError as error:
            if error.code != 429 or wait is None:
                error.msg = error.read().decode()  # Finchvox says what to change.
                raise
            time.sleep(wait)


def ask(question):
    """Every row, or every group, of a question across all its pages."""
    while True:
        items, page = [], dict(question)
        try:
            while True:
                result = call("/api/v1/query", page)
                items += result["rows"] if "rows" in result else result["groups"]
                if not result["next_cursor"]:
                    return items
                page["cursor"] = result["next_cursor"]
        except HTTPError as error:
            if error.code != 409:  # 409: calls changed while paging, so start again.
                raise
```

List the slowest replies in a window, with links that open each one in replay:

```python
import pandas as pd

window = {"from": "2026-12-08T09:00:00Z", "to": "2026-12-08T10:00:00Z"}
slow = pd.DataFrame(ask({**window, "dataset": "turns",
                         "filters": [{"field": "reply_latency_ms", "op": "gt", "value": 3000}],
                         "sort": {"field": "reply_latency_ms", "direction": "desc"}}))
slow["trace_url"] = FINCHVOX + slow["trace_url"]
slow[["session_id", "service_version", "reply_latency_ms", "trace_url"]]
```

Compare releases. Each group becomes one row, with each metric's value and how many calls it covers:

```python
groups = ask({**window, "dataset": "turns", "group_by": ["service_version"],
              "filters": [{"field": "role", "op": "eq", "value": "agent"},
                          {"field": "status", "op": "eq", "value": "spoken"}],
              "metrics": [{"function": "count", "name": "replies"},
                          {"function": "p95", "field": "reply_latency_ms"}]})
pd.DataFrame([{**group["values"],
               **{name: metric.get("value", metric.get("share")) if isinstance(metric, dict) else metric
                  for name, metric in group["metrics"].items()},
               "calls": group["coverage"]["calls_with_rows"]}
              for group in groups])
```

With an **Everything** key, read the first slow call's [transcript](../read-a-call/#read-the-transcript-and-cut-a-turn-from-the-recording) as a table:

```python
transcript = call(f"/api/v1/sessions/{slow.session_id[0]}/transcript")
pd.DataFrame(transcript["lines"])[["start_seconds", "role", "content", "turn_status"]]
```

The table keeps a `share` metric's fraction and a `slowest` metric's list of examples. For how many rows each number came from (`measured` and `of`, or `matching` and `of`), read `group["metrics"]` directly.
