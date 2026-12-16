---
title: Analysis API and CLI
description: Ask questions across saved LiveKit calls, such as reply time by release, tokens by model or bookings your agent confirmed, using the local API or CLI.
---

The command-line interface (CLI) uses the same versioned `/api/v1` analysis API that scripts and AI agents can call. For example, `finchvox query question.json` sends the question to `POST /api/v1/query`. A question reads saved evidence; it doesn't change saved calls. Browser replay and voice-agent uploads (`/ingest`) use separate routes and credentials.

Nothing is set up in advance: you choose the rows, the calculations and the grouping when you ask. The [catalog](#operations) lists every field and the calculations each one allows.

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
      "p95_reply_latency_ms": 2910,
      "over_3s": {"share": 0.14, "matching": 10, "of": 74},
      "slowest_reply_latency_ms": [{"session_id": "s-31", "span_id": "a4", "value": 4874, "url": "/sessions/s-31#trace?span=a4"}]
    },
    "coverage": {"calls_with_rows": 22, "calls_active": 24}
  }],
  "totals": {"...": "the same metrics over every group"},
  "coverage": {"calls_active": 49, "calls_with_rows": 46}
}
```

Report the numbers with their coverage, for example: "On r42, LiveKit timed 74 of 88 heard replies in 22 of 24 calls; 14% of those took over 3 s, at a 95th percentile of 2.9 s." This question is `examples.reply_time_by_release` in the catalog.

## Find and cite a slow reply

Each `slowest` entry links to its turn. You can also list the replies themselves: leave out `metrics` and sort the rows. Save this as `slow.json`:

```json
{"dataset": "turns", "from": "2026-12-08T09:00:00Z", "to": "2026-12-08T10:00:00Z",
 "filters": [{"field": "reply_latency_ms", "op": "gt", "value": 3000}],
 "sort": {"field": "reply_latency_ms", "direction": "desc"}}
```

1. Sign the CLI in once (see [timing access](#timing-access)), then run `finchvox query slow.json` if you installed Finchvox locally. With the Docker quickstart, run the CLI inside the container with a [script timing credential](#timing-access) and send the file over standard input:

   ```sh
   docker exec -i -e FINCHVOX_TIMING_TOKEN=<credential> finchvox finchvox query - < slow.json
   ```

   In PowerShell, use `Get-Content -Raw slow.json | docker exec -i -e FINCHVOX_TIMING_TOKEN=<credential> finchvox finchvox query -`. Read `total_count` for the number of matching rows, including rows beyond the current page.
2. Open a row's `trace_url` on the same Finchvox server, signed in. For example, append `/sessions/demo-a#trace?span=reply` to `http://127.0.0.1:3000`.
3. To read the model, speech, or tool steps under that turn, run `finchvox span demo-a reply` with the row's `session_id` and `span_id`. The answer also gives the turn's timings: the reply time and where it came from, any estimate, and the stage timings recorded on that turn. In Docker, prefix the command with `docker exec finchvox`.

To rank calls rather than replies, group by `session_id` and sort by a metric, for example `examples.calls_with_most_slow_replies`. Grouping by `session_id` makes one group per saved trace (for turns, the call's conversation trace), so it needs `sort` by a metric and a `limit` of at most 50.

### Replies LiveKit didn't time

LiveKit doesn't time a reply that restarted because the caller kept talking, and those are often the slowest. In `turns`, such a reply has an empty `reply_latency_ms`, never zero, so the `timed` share above shows how complete the timings are. For an untimed reply, Finchvox estimates the wait from the session report: the agent's speech start minus the caller's last speech stop since the previous reply. That's the same estimate as the hollow points on the replay chart, and it is stored separately in `estimated_reply_latency_ms`. `examples.untimed_replies` counts the untimed replies and gives the largest estimate and the slowest examples. Report an estimate as an estimate, for example: "LiveKit timed 13 of 17 replies, the slowest at 2.8 s; one untimed reply took about 4.9 s by the speech times."

A reply cut off after it started playing can still carry LiveKit's timing; its `status` is `partly_played`, so it is outside the heard-replies filter above.

## Find a failed tool step

Use `examples.tool_errors` from the catalog or ask `spans` for `category` equal to `"tool"` and `is_error` equal to `true`. Open the result's `trace_url` on your Finchvox server for the exact failed step. `examples.tool_outcomes_by_name` counts successes and failures for each tool. A retry shows as one failure and one success. A tool reporting success isn't proof of a business outcome, such as an order the till actually took; only the system that owns that outcome can confirm it. For a small window, `examples.tool_context` can show failed steps, their parent steps, and later attempts in one page.

## Model usage

`spans` keeps the model and token counts LiveKit records on each request: `provider`, `request_model`, `response_model`, `input_tokens`, `output_tokens` and `finish_reason`. `examples.tokens_by_model` sums the tokens for each model and release. Speech-to-text and text-to-speech requests carry their model names too, so filter on `category` to compare one kind at a time.

## Track agent versions

To compare versions of your agent, you need two answers for every call:

1. **Which build ran it?** That is the **release**.
2. **Which prompt, variant or setting did it use?** Those are **labels** you choose.

Finchvox keeps the two apart because they change in different ways. A release changes with every deploy. A prompt version or an A/B variant changes when you decide it does, sometimes without a deploy.

### Name the release

Finchvox compares releases by `service_version`, OpenTelemetry's standard release label. Let the build set it from the git commit, so every deploy is named and nobody bumps a number by hand:

```dockerfile
ARG GIT_SHA=dev
ENV OTEL_RESOURCE_ATTRIBUTES=service.version=${GIT_SHA}
```

Build with `docker build --build-arg GIT_SHA=$(git rev-parse --short HEAD) ...` and tag the image with the same value; rolling back to an older image brings back its own release name. This works with `LIVEKIT_OBSERVABILITY_URL` and with the Finchvox package alike. It is the on-premises counterpart of LiveKit Cloud's deploy versions. For more, see [Name each release](../livekit-capture/#name-each-release).

### Label calls

Anything else you want to compare by is a label: a prompt version, an environment, an A/B variant. Write it as an attribute named `finchvox.label.<key>`, and set it at whichever scope fits:

| Scope | Set with | Labels |
| --- | --- | --- |
| Deployment | `OTEL_RESOURCE_ATTRIBUTES=finchvox.label.environment=staging` | every call from that worker |
| Program | `finchvox.livekit.init(metadata={...})`, or LiveKit's `set_tracer_provider(..., metadata={...})` at the top of `agent.py` | every step from then on |
| Call | `trace.get_current_span().set_attribute("finchvox.label.variant", "b")` during the call | the whole call, unless another step disagrees (then no value) |
| Event | `record_measurement(..., labels={...})` ([measurements](#count-what-your-agent-confirms)) | that measurement |

When two scopes set the same key, the narrower one wins: event, then step, then call, then deployment.

For example, to compare prompt versions, keep the version in git next to the prompt and label the program with it (the value is invented):

```python
finchvox.livekit.init(metadata={"finchvox.label.prompt_version": "3"})
```

With no Finchvox package, pass the same `metadata` to LiveKit's own `set_tracer_provider()` at the top of `agent.py`, with a provider that has your service name; see [Name each release](../livekit-capture/#name-each-release). Then compare in any question:

```json
{"dataset": "turns", "from": "2026-12-08T09:00:00Z", "to": "2026-12-08T10:00:00Z",
 "group_by": ["labels.prompt_version"],
 "metrics": [{"function": "p95", "field": "reply_latency_ms"}]}
```

Filter or count by a label the same way, and a rows query shows each row's `labels`. Grouped only by labels and `service_name`, `service_version` or `deployment_id`, each group reports its own `calls_active`, so "prompt 4 is slower" comes with how many calls ran prompt 4.

A key starts with a lowercase letter, followed by lowercase letters, digits and `_`, up to 32 characters. Each place holds up to eight labels, with values up to 64 characters; text, whole numbers and true/false are accepted.

### What you get without doing anything

- **Model changes.** LiveKit records the speech-to-text, language-model and voice model names on every call, so `request_model` separates them (see [Model usage](#model-usage)).
- **Before and after.** Ask the same question for the window before a change and the window after it.

### What doesn't work, on purpose

- **Unprefixed metadata**, such as `agent.version`, stays an ordinary span attribute that analysis ignores. Only the `finchvox.label.` prefix opts a value in, so nothing becomes groupable by accident.
- **Personal data in labels.** Labels are returned and can be grouped, so anyone with a timing or content key can read them. Finchvox doesn't inspect label values; what goes into one is your agent's choice. Keep names, phone numbers and addresses out of labels, and put per-record values such as an order number in a measurement's ID, which is only ever counted. For conversation content, LiveKit's `allow_pii=False` is the control: it strips the attributes LiveKit marks as private before they leave the agent.
- **Malformed labels** are dropped and counted in the catalog's `index` as `labels_dropped`: a key that breaks the pattern above, more than eight in one place, or a value that isn't text up to 64 characters, a whole number or true/false.
- **Participant attributes** (`local_participant.set_attributes`) are for your client app and never reach the traces.

## Count what your agent confirms

Finchvox sees what LiveKit records: turns, timings, models and tool calls. It can't see whether the till accepted an order. Where a question needs a fact like that, have the agent's own code record it as a measurement at the moment it becomes true, and ask the `measurements` dataset.

A measurement is a span event named `finchvox.measurement`, added with the OpenTelemetry API, which LiveKit already installs. It works on the default `LIVEKIT_OBSERVABILITY_URL` hookup without the Finchvox package: the event travels with the trace through LiveKit's own uploader. Call it inside a tool or `on_session_end`, where LiveKit is recording a span. The order number and branch below are invented:

```python
from opentelemetry import trace

trace.get_current_span().add_event("finchvox.measurement", {
    "finchvox.measurement.name": "booking_confirmed",
    "finchvox.measurement.value": 1,
    "finchvox.measurement.id": "R17:O301",
    "finchvox.label.branch": "nasr-city",
})
```

With the [Python integration](../../guides/python-integration/), `finchvox.livekit.record_measurement("booking_confirmed", 1, id="R17:O301", labels={"branch": "nasr-city"})` adds the same event. It checks the rules below and logs a warning instead of raising, including when no span is recording.

- **Name**: starts with a lowercase letter, followed by lowercase letters, digits, `_` and `.`, up to 64 characters in all, such as `booking_confirmed`. Names starting with `finchvox.` or `lk.` are reserved.
- **Value**: a finite number, such as 1 for "it happened" or an amount. **Unit** (`finchvox.measurement.unit`) is optional, up to 32 characters.
- **ID**: optional, text or a whole number up to 128 characters: your own ID for what was measured, such as an order number. It is stored as `business_id`, which only `count_distinct` can use. It is never returned, filtered or grouped, so a question can't look one up. Counting distinct IDs means a retry recorded twice counts once.
- **Labels**: `finchvox.label.<key>` attributes on the event, such as the branch. They follow the [label rules](#label-calls) and win over the labels of the call and the step the event was recorded in.

Finchvox skips an event that breaks these rules instead of failing the upload. The catalog's `index` counts skipped events in `measurements_skipped`.

To count confirmed bookings per branch, use `examples.bookings_by_branch`:

```json
{"dataset": "measurements", "from": "2026-12-08T09:00:00Z", "to": "2026-12-08T10:00:00Z",
 "filters": [{"field": "name", "op": "eq", "value": "booking_confirmed"}],
 "group_by": ["labels.branch"], "totals": true,
 "metrics": [{"function": "count_distinct", "field": "business_id", "name": "bookings"},
             {"function": "count_distinct", "field": "call_id", "name": "calls"}]}
```

Filter, group or count by a label as `labels.<key>`. An ID is counted across everything not grouped, so make it unique across that scope. Group by the label that scopes it, here the branch, or send a scoped ID such as `R17:O301`. A new measurement name needs no change to Finchvox: `examples.measurement_names` lists the names recorded in a window.

Where you set a label decides whether you get a rate or only a count. Set on the [call or wider](#label-calls), every call carries it, booked or not, so each group's `calls_active` counts all its calls: 29 of 50 calls booked. Set only on the event, a call without a booking has no value, so Finchvox can't count a group's calls and reports its `calls_active` as `null`: you get bookings per group, but no rate.

### Example: did a release lose orders?

A restaurant chain takes phone orders with a voice agent at two branches, and the agent labels every call with its branch. On Monday it ships release `r42` with a new prompt. By Wednesday the manager asks whether `r42` lost orders. Finchvox already shows how the calls went: reply times, models, and whether `place_order` reported an error. A tool reporting success doesn't mean the order reached the kitchen. The till may have refused it, or the caller may have hung up before confirming. So the agent records `booking_confirmed` where the till returns a ticket, as in the snippet above, with the ticket number as the ID.

To compare releases, group the bookings by `service_version`:

```json
{"dataset": "measurements", "from": "2026-12-07T00:00:00Z", "to": "2026-12-10T00:00:00Z",
 "filters": [{"field": "name", "op": "eq", "value": "booking_confirmed"}],
 "group_by": ["service_version"], "totals": true,
 "metrics": [{"function": "count_distinct", "field": "business_id", "name": "bookings"}]}
```

The answer looks like this (numbers invented):

```json
{"groups": [
  {"values": {"service_version": "r41"}, "metrics": {"bookings": 41},
   "coverage": {"calls_with_rows": 40, "calls_active": 52}},
  {"values": {"service_version": "r42"}, "metrics": {"bookings": 30},
   "coverage": {"calls_with_rows": 29, "calls_active": 50}}
]}
```

`calls_with_rows` is the number of calls with at least one booking. `calls_active` is every call on that release in the window, so the booking rate fell from 40 of 52 calls (77%) to 29 of 50 (58%). A ticket recorded twice, for example by a retry, counts once. To see whether the drop is at one branch or both, add `labels.branch` to `group_by`. The branch is on every call, so each branch's `calls_active` counts its calls whether they booked or not, and each branch gets its own booking rate.

The numbers lead back to calls you can open. A `measurements` row has the `session_id` of the trace it was recorded in. A tool runs in the call's conversation trace, so that ID is the same `session_id` as the call's row in `calls`. An event from `on_session_end` is in LiveKit's separate shutdown trace instead. Compare the booked session IDs with the `calls` rows for the window to find the `r42` calls without a booking, then open one in replay. You might hear, for example, the agent read the address back wrongly three times until the caller gave up: a cause a booking count alone wouldn't show. The next fact to count, such as `readback_corrected` when the caller corrects the agent, is one more line in the agent.

## How to read results

| Dataset | One row represents |
| --- | --- |
| `calls` | One call: its conversation trace together with any related trace, such as the separate shutdown trace LiveKit 1.9 sends. |
| `turns` | One caller or agent turn, including agent turns that never spoke, or a reply timing from the report that LiveKit couldn't link to a turn. |
| `spans` | One saved step, such as `llm_request` or `function_tool`. |
| `measurements` | One `finchvox.measurement` event the agent recorded, with the span it was recorded in. |

- **Time window.** Every dataset selects rows whose call started in the window (`call_start` on turns, spans and measurements, `start_time` on calls). A call and all of its rows land in the same window, even a timing or measurement recorded after the window ended.
- **Coverage.** Every answer with metrics reports `calls_active`, the calls that started in the window, and `calls_with_rows`, the calls with at least one matching row. Grouped only by `service_name`, `service_version`, `deployment_id` or [`labels.<key>`](#label-calls), each group gets its own `calls_active`, using the call's labels; a turn or span carries its own emitting service, which can differ. A group's `calls_active` is `null` when the calls don't carry its value, for example a label set only on a measurement. Otherwise `calls_active` is given once for the whole answer.
- **Metrics.** `count` counts rows, or with a field, rows that have a value. `count_distinct` works on `call_id`, `session_id` and a measurement's `business_id`; `call_id` and `business_id` allow nothing else. `sum`, `avg`, `min` and `max` work on numbers; `min` and `max` also work on timestamps. `p50`, `p90`, `p95` and `p99` return an actual value from the rows (DuckDB's `quantile_disc`), so a percentile is a reply you could open. `share` gives the fraction of rows that meet a condition, out of the rows that have a value; with `is_null` or `not_null` it is out of every row. `slowest` and `fastest` return up to five rows with the highest or lowest value, with links and a fixed order for ties.
- **Totals.** With `totals: true`, the answer also holds every metric over all groups together, read in the same snapshot as the groups.
- **Measured and estimated.** `reply_latency_ms` is LiveKit's timing; `reply_latency_source` says whether it was recorded on the turn span or taken from the session report. Estimates are only ever in `estimated_reply_latency_ms`. Reply latency describes what the SDK measured rather than what the caller heard.
- **Labels.** For comparisons, use `service_name`, `service_version`, `deployment_id`, or your own labels as `labels.<key>` (see [Label calls](#label-calls)). Turns and spans carry the labels of the service that emitted them; calls carry their conversation trace's.
- **Stage timings.** `transcription_delay_ms`, `end_of_turn_delay_ms`, `turn_hook_ms` and `queue_wait_ms` are stored once per turn, on the caller's turn, because LiveKit copies them onto the agent turn that answers.

The catalog's `index` counts saved traces, turns, and spans without the timestamps a window needs, the measurement events it skipped, and the labels it dropped. For missing results, see [Troubleshooting](../../guides/troubleshooting/#replay-works-but-analysis-results-are-missing).

## Operations

| HTTP on the local server | CLI |
| --- | --- |
| `GET /api/v1/catalog` | `finchvox catalog` |
| `POST /api/v1/query` | `finchvox query question.json` |
| `GET /api/v1/sessions/{session_id}/spans` | `finchvox spans demo-a` |
| `GET /api/v1/sessions/{session_id}/spans/{span_id}` | `finchvox span demo-a reply` |

Use the catalog for the supported fields, the filters and calculations each allows, and examples. With the Docker quickstart, use `docker exec -e FINCHVOX_TIMING_TOKEN=<credential> finchvox finchvox catalog`. For request and response definitions, open [`/openapi.json`](http://127.0.0.1:3000/openapi.json) in a signed-in browser (the Sessions page links to it as **API reference (JSON)**). Swagger (`/docs`) and ReDoc are off. For a CLI installed on your machine, pass `--url` to query a different address, for example `finchvox catalog --url http://127.0.0.1:3200`.

Questions are limited to a 31-day window, 200 rows or groups per page, and eight metrics. Each question runs on its own reader with a 10-second limit, so a heavy one can't slow uploads; a question stopped at the limit answers `422` and asks for a shorter window, more filters, or fewer groupings. When a result has a `next_cursor`, repeat the same question with that cursor. A `409` means the evidence changed; start again at page one.

See [API access](../data-and-privacy/#api-access) for what a client that can reach the local server can read.

## Timing access

Analysis reads need a timing credential or a content key, even on `127.0.0.1`. Sign in with the bundled CLI (the address is HTTPS, or loopback HTTP):

```sh
finchvox login --url http://127.0.0.1:3000
finchvox query question.json --url http://127.0.0.1:3000
finchvox logout --url http://127.0.0.1:3000
```

For a network instance, use its HTTPS origin, for example `https://127.0.0.1:3443`. The browser asks you to allow timing access, then hands a one-time code to the CLI on the same computer. The CLI stores its own credential in the OS credential store for that origin, which needs the CLI extra: install `finchvox[cli]` (the server and its container image leave it out). Scripts can skip sign-in and set `FINCHVOX_TIMING_TOKEN` instead. The credential expires after 30 days. Logout revokes that device's CLI credential and keeps the browser signed in. Pass `--ca-file /path/to/company-ca.pem` on each command if your Python environment does not trust the issuing certificate.

For unattended scripts, use **Settings → Script and agent access** in a signed-in browser and choose **Create timing key**. Supply the credential as an `Authorization: Bearer …` header or give it to the bundled CLI through `FINCHVOX_TIMING_TOKEN`. Creating a replacement or pressing **Revoke** invalidates the previous one. Use HTTPS when the address is not loopback. A timing credential can read the four analysis operations; evidence links open under a separate browser session. It cannot fetch recordings, raw traces, transcripts, tool payloads, or archives. An AI agent that also needs transcripts and audio uses a [content key](../settings/#let-an-ai-agent-read-calls) from the same page instead: it makes the same analysis reads as well as reading the calls.

## Send a question from Python

Use the `question.json` file from [Ask a question across calls](#ask-a-question-across-calls) and a script timing credential (the value below is invented). From the same directory, send it with Python's standard HTTP client:

```python
import json
from pathlib import Path
from urllib.request import Request, urlopen

request = Request(
    "http://127.0.0.1:3000/api/v1/query",
    data=Path("question.json").read_bytes(),
    headers={
        "Content-Type": "application/json",
        "Authorization": "Bearer q7Wm2ZkP9xT4vN1cRb8LdF3sHyU6eAoJgXiK0tMnVzE",
    },
)
with urlopen(request, timeout=15) as response:
    result = json.load(response)
for group in result["groups"]:
    print(group["values"], group["metrics"]["p95_reply_latency_ms"], group["coverage"])
```
