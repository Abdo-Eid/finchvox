---
title: Label and measure calls
description: Name each release, label calls with a prompt version or variant, and record facts such as confirmed bookings so analysis can compare them.
---

Finchvox already knows what LiveKit records: turns, timings, models and tool calls. To compare versions of your agent, or to count something only your agent's code knows, such as an order the till accepted, the agent adds a little information to its traces. This page shows how. To ask the questions themselves, see [Ask questions across calls](../ask-across-calls/).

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

Build with `docker build --build-arg GIT_SHA=$(git rev-parse --short HEAD) ...` and tag the image with the same value; rolling back to an older image brings back its own release name. This works with `LIVEKIT_OBSERVABILITY_URL` and with the Finchvox package alike. It is the on-premises counterpart of LiveKit Cloud's deploy versions. For more, see [Name each release](../../reference/livekit-capture/#name-each-release).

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

With no Finchvox package, pass the same `metadata` to LiveKit's own `set_tracer_provider()` at the top of `agent.py`, with a provider that has your service name; see [Name each release](../../reference/livekit-capture/#name-each-release). Then compare in any question:

```json
{"dataset": "turns", "from": "2026-12-08T09:00:00Z", "to": "2026-12-08T10:00:00Z",
 "group_by": ["labels.prompt_version"],
 "metrics": [{"function": "p95", "field": "reply_latency_ms"}]}
```

Filter or count by a label the same way, and a rows query shows each row's `labels`. Grouped only by labels and `service_name`, `service_version` or `deployment_id`, each group reports its own `calls_active`, so "prompt 4 is slower" comes with how many calls ran prompt 4.

A key starts with a lowercase letter, followed by lowercase letters, digits and `_`, up to 32 characters. Each place holds up to eight labels, with values up to 64 characters; text, whole numbers and true/false are accepted.

### What you get without doing anything

- **Model changes.** LiveKit records the speech-to-text, language-model and voice model names on every call, so `request_model` separates them (see [Model usage](../ask-across-calls/#model-usage)).
- **Before and after.** Ask the same question for the window before a change and the window after it.

### What doesn't work, on purpose

- **Unprefixed metadata**, such as `agent.version`, stays an ordinary span attribute that analysis ignores. Only the `finchvox.label.` prefix opts a value in, so nothing becomes groupable by accident.
- **Personal data in labels.** Labels are returned and can be grouped, so anyone with a **Numbers only** or **Everything** key can read them. Finchvox doesn't inspect label values; what goes into one is your agent's choice. Keep names, phone numbers and addresses out of labels, and put per-record values such as an order number in a measurement's ID, which is only ever counted. For conversation content, LiveKit's `allow_pii=False` is the control: it strips the attributes LiveKit marks as private before they leave the agent.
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

With the [Python integration](../python-integration/), `finchvox.livekit.record_measurement("booking_confirmed", 1, id="R17:O301", labels={"branch": "nasr-city"})` adds the same event. It checks the rules below and logs a warning instead of raising, including when no span is recording.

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
