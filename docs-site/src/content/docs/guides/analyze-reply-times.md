---
title: Analyze reply times
description: Find slow LiveKit calls from a notebook or an analyst client and link back to the recorded model, speech, and tool steps.
---

Start with a time window and a threshold, such as “Which calls starting between 09:00 and 10:00 UTC had a measured reply over three seconds?” Finchvox reports the timings LiveKit recorded. These timings do not measure what the caller heard or explain why a model or tool was slow.

## Find the API

On your local **Sessions** page, open **API reference (JSON)** (`/openapi.json`), or use `/docs` on the same server. This workflow uses three reads:

| Request | What to use |
| --- | --- |
| `GET /api/sessions?page=1` | Each LiveKit session's `session_id` and `start_time` (Unix seconds). Follow `has_next_page` to read older pages. The listed duration is the full call duration. |
| `GET /api/sessions/{session_id}/metrics` | `user_bot_latency.data_points`: measured reply times in `latency_ms`. Missing measurements do not count as fast replies. |
| `GET /api/sessions/{session_id}/turns/{span_id}` | Timing and trace links for one saved agent turn. Steps include model requests, speech, and tools. A reply reported without a saved turn may have no link. |

Use test calls with analyst clients. These reads avoid requesting raw call content, but the local app does not enforce a separate analyst permission. See [API access](../../reference/data-and-privacy/#api-access).

## Compare calls from Python

Run this in a notebook or a Python shell. Set the two UTC timestamps to your test window. The start is inclusive and the end is exclusive. The example counts calls, so a call with several slow replies appears once, with its slowest measured reply.

```python
from datetime import datetime
from json import load
from urllib.error import HTTPError
from urllib.request import urlopen

base = "http://127.0.0.1:3000"
start = datetime.fromisoformat("2026-12-07T09:00:00+00:00").timestamp()
end = datetime.fromisoformat("2026-12-07T10:00:00+00:00").timestamp()
threshold_ms = 3000


def get(path):
    with urlopen(base + path, timeout=10) as response:
        return load(response)


def livekit_calls_in_window():
    page = 1
    while True:
        result = get(f"/api/sessions?page={page}")
        for call in result["sessions"]:
            started = call["start_time"]
            if call["platform"] == "livekit" and started is not None and start <= started < end:
                yield call["session_id"]
        if not result["has_next_page"]:
            break
        page += 1


measured = 0
missing = 0
slow_calls = []
for session_id in dict.fromkeys(livekit_calls_in_window()):
    path = f"/api/sessions/{session_id}"
    latency = get(f"{path}/metrics")["user_bot_latency"]
    points = latency["data_points"] if latency else []
    if not points:
        missing += 1
        continue
    measured += 1
    slowest = max(points, key=lambda point: point["latency_ms"])
    if slowest["latency_ms"] <= threshold_ms:
        continue
    row = {"session_id": session_id, "reply_ms": slowest["latency_ms"], "evidence": None}
    if span_id := slowest.get("span_id"):
        try:
            row["evidence"] = get(f"{path}/turns/{span_id}")
        except HTTPError as error:
            if error.code != 404:
                raise
    slow_calls.append(row)

print({"slow": len(slow_calls), "measured": measured, "missing": missing})
```

Inspect `slow_calls` as notebook rows. In each row, `evidence.steps` includes `duration_ms`, `first_output_ms` where available, and `trace_url` for the exact step. Prefix a `trace_url` with `base` to open it. A missing value means unavailable or not applicable. Stages may overlap, so don't add their durations. If `step_count` exceeds the number of returned steps, the timing response is partial.

For example, a result might show **one slow call out of two measured, with one call missing timing**. If the slow call measured 3.7 seconds and its model step took 3.2 seconds to produce its first output, say that the trace shows where most of the recorded time went. The calls counted as measured can still have individual replies with missing timings.
