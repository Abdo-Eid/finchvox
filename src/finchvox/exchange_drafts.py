"""Project the model requests a LiveKit turn made and what the caller heard of each."""

import json
from bisect import bisect_left, bisect_right
from collections import defaultdict
from typing import Any

from finchvox.adapters.base import BaseTraceAdapter
from finchvox.conversation import ABANDONED, agent_turn_status
from finchvox.trace_fields import milliseconds, span_ancestry, timestamp_nano

_DISCARD_EVENT = "preemptive_generation_discarded"


def _attribute(span: dict, key: str) -> Any:
    for attribute in span.get("attributes") or []:
        if attribute.get("key") == key:
            return BaseTraceAdapter._decode_otel_value(attribute.get("value", {}))
    return None


def _json_attribute(span: dict, key: str) -> Any:
    value = _attribute(span, key)
    if isinstance(value, str):
        try:
            return json.loads(value)
        except (json.JSONDecodeError, TypeError):
            return None
    return value


def _coerce_text(value: Any) -> str | None:
    if value is None:
        return None
    if isinstance(value, str):
        return value if value.strip() else None
    if isinstance(value, (int, float, bool)):
        return str(value)
    return None


def _start(span: dict) -> int | None:
    return timestamp_nano(span.get("start_time_unix_nano"))


def _request_order(span: dict) -> tuple:
    start = _start(span)
    return start is None, start or 0, span.get("span_id_hex") or ""


def _output_messages(span: dict) -> list[dict] | None:
    value = _json_attribute(span, "gen_ai.output.messages")
    if isinstance(value, dict):
        return [value]
    return value if isinstance(value, list) else None


def _text_from_messages(messages: list[dict] | None) -> str | None:
    if not messages:
        return None
    texts = []
    for message in messages:
        if not isinstance(message, dict):
            continue
        parts = message.get("parts")
        if isinstance(parts, list):
            for part in parts:
                if isinstance(part, dict) and part.get("type") == "text":
                    text = _coerce_text(part.get("content"))
                    if text:
                        texts.append(text)
        elif content := _coerce_text(message.get("content")):
            texts.append(content)
    return "\n".join(texts) if texts else None


def _output_text(span: dict, messages: list[dict] | None) -> str | None:
    # Only the response side. The generic adapter also accepts lk.pii.input_text
    # and lk.pii.chat_ctx, which are the model's input, not this draft's text.
    text = _coerce_text(_attribute(span, "lk.pii.response.text"))
    if text:
        return text
    return _text_from_messages(messages)


def _request_record(span: dict) -> tuple[dict | None, dict]:
    messages = _json_attribute(span, "gen_ai.input.messages")
    instructions = _json_attribute(span, "gen_ai.system_instructions")
    base_id = _attribute(span, "lk.input.base_span_id")
    dropped = _attribute(span, "lk.input.dropped_from_base")
    is_delta = bool(_attribute(span, "lk.input.delta")) or base_id is not None

    if not is_delta:
        if messages is None and instructions is None:
            return None, {"request": "not recorded"}
        return {"instructions": instructions, "messages": messages, "complete": True}, {}

    # LiveKit can store only the change from a preceding request, often in a
    # different exchange. Keep the recorded data and its saved link.
    return {
        "instructions": instructions,
        "messages": messages,
        "complete": False,
        "base_span_id": base_id,
        "dropped_from_base": dropped,
    }, {"request": "LiveKit recorded only changes from the base request"}


def _discard_times(turn: dict) -> list[int]:
    times = []
    for event in turn.get("events") or []:
        if not isinstance(event, dict) or event.get("name") != _DISCARD_EVENT:
            continue
        stamp = timestamp_nano(event.get("time_unix_nano"))
        if stamp is not None:
            times.append(stamp)
    return sorted(times)


def _previous_request(starts: list[int], boundary: int, *, inclusive: bool = False) -> int | None:
    index = (bisect_right if inclusive else bisect_left)(starts, boundary) - 1
    if index < 0 or (index > 0 and starts[index] == starts[index - 1]):
        return None
    return index


def _request_links(descendants: list[dict], discards: list[int]) -> tuple[list[dict], set[int], set[int]]:
    requests = sorted(
        (span for span in descendants if span["name"] == "llm_request"),
        key=_request_order,
    )
    starts = [start for span in requests if (start := _start(span)) is not None]
    tool_rounds = {
        index for child in descendants if child["name"] == "function_tool"
        and (start := _start(child)) is not None
        and (index := _previous_request(starts, start, inclusive=True)) is not None
    }
    replaced = set()
    previous_discard = 0
    # LiveKit stamps the discard before the old request finishes cancelling.
    # The preceding request start identifies it even when requests overlap.
    for stamp in discards:
        index = _previous_request(starts, stamp)
        if index is not None and starts[index] >= previous_discard and index not in tool_rounds:
            replaced.add(index)
        previous_discard = stamp
    return requests, tool_rounds, replaced


def _final_request(requests: list[dict], tool_rounds: set[int], replaced: set[int]) -> int | None:
    """The request whose answer the turn tried to speak. Earlier requests don't inherit its playout."""
    last = len(requests) - 1
    return last if last >= 0 and last not in tool_rounds and last not in replaced else None


def count_dropped_drafts(spans: list[dict]) -> int:
    """Count dropped drafts in a call without reading request content.

    The same rule as ``draft_records``: a request replaced inside its turn, plus
    the final request of a turn abandoned before anything played. A request that
    only led to a tool round is never a dropped draft.
    """
    turns = {s["span_id_hex"]: s for s in spans if s["name"] == "agent_turn" and s.get("span_id_hex")}
    if not turns:
        return 0
    ancestry = span_ancestry(spans, set(turns))
    steps = defaultdict(list)
    for span in spans:
        if span["name"] in ("llm_request", "function_tool"):
            owner = ancestry.get(span.get("span_id_hex")) or ancestry.get(span.get("parent_span_id_hex"))
            if owner in turns:
                steps[owner].append(span)
    dropped = 0
    for key, turn in turns.items():
        requests, tool_rounds, replaced = _request_links(steps[key], _discard_times(turn))
        dropped += len(replaced)
        if agent_turn_status(turn) == ABANDONED and _final_request(requests, tool_rounds, replaced) is not None:
            dropped += 1
    return dropped


def draft_records(turn: dict, descendants: list[dict], *, playout: str | None) -> list[dict]:
    """One record per LLM request in ``turn``, in the order the model made them.

    ``playout`` is ``"no"`` exactly when ``agent_turn_status`` says the turn was
    abandoned, so ``count_dropped_drafts`` counts the same drafts.
    """
    requests, tool_rounds, replaced = _request_links(descendants, _discard_times(turn))
    final_request = _final_request(requests, tool_rounds, replaced)
    played_ms = milliseconds(turn["_normalized"].get("playout_position_seconds"))
    records = []

    for index, span in enumerate(requests):
        missing = {}
        played_seconds = None
        drop_link = None
        if index in replaced:
            played, drop_link = "no", "guessed from time"
        elif playout == "no":
            played = "no"
            if index == final_request:
                drop_link = "saved parent"
        elif index == final_request and playout is not None:
            played = playout
            if played == "part" and played_ms is not None:
                played_seconds = played_ms / 1000
        else:
            played = None
            missing["played"] = (
                "the request led to a tool round" if index in tool_rounds else "no speech evidence for this request"
            )

        output = _output_messages(span)
        text = _output_text(span, output)
        request, request_missing = _request_record(span)
        record = {
            "span_id": span.get("span_id_hex"),
            "agent_turn": turn.get("span_id_hex"),
            "text": text,
            "played": played,
            "played_seconds": played_seconds,
            "dropped": drop_link is not None,
            "drop_link": drop_link,
            "missing": missing,
        }
        if request is not None:
            record["request"] = request
        if output is not None:
            record["output"] = output
        if text is None:
            missing["text"] = "not recorded"
        missing.update(request_missing)
        records.append(record)

    return records


def dropped_draft_count(drafts: list[dict]) -> int:
    """Count replacements and abandoned drafts, never ordinary tool rounds."""
    return sum(draft["dropped"] for draft in drafts)
