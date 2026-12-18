"""Join the saved evidence for a caller turn and the replies that followed."""

from bisect import bisect_right
from collections import defaultdict
from dataclasses import dataclass, field
from typing import Literal, NotRequired, TypedDict

from finchvox.adapters import get_adapter
from finchvox.conversation import ABANDONED, PARTLY_PLAYED, SPOKEN, agent_turn_status
from finchvox.conversation_replay import (
    add_recording_timing,
    conversation_messages,
    transcript_messages,
)
from finchvox.exchange_drafts import draft_records, dropped_draft_count
from finchvox.livekit_report import NOT_IN_HISTORY, report_events
from finchvox.metrics import Metrics, ReplyMeasurement
from finchvox.session import Session
from finchvox.session_repository import ReplayRepository
from finchvox.trace_fields import (
    elapsed_ms,
    milliseconds,
    span_ancestry,
    span_trace_url,
    timestamp_nano,
    trace_bounds,
    unique_spans,
)

_CALLER = "user_turn"
_AUDIO_FIELDS = ("audio_start_seconds", "audio_end_seconds", "audio_channel", "ffmpeg_command")
_STATUS = {"full": SPOKEN, "part": PARTLY_PLAYED, "no": ABANDONED}


class ExchangeHistoryLine(TypedDict):
    """One line of the call's history that belongs to an exchange."""

    role: str
    content: str
    link: Literal["matched transcript", "guessed from time", "guessed from time; no matching turn"]


class ExchangeTiming(TypedDict):
    """Milliseconds for each stage of a reply; None where LiveKit recorded no usable value."""

    transcription_delay_ms: float | None
    extra_end_of_turn_wait_ms: float | None
    model_first_output_ms: float | None
    first_audio_ms: float | None
    other_overhead_ms: float | None
    total_ms: float | None
    total_source: Literal["estimated", "measured"] | None


class ExchangeDraftRequest(TypedDict):
    """The model request behind a draft, as LiveKit saved it; a delta request also names its base."""

    instructions: object
    messages: object
    complete: bool
    base_span_id: NotRequired[object]
    dropped_from_base: NotRequired[object]


class ExchangeDraft(TypedDict):
    """One model request the agent made for a turn, and whether the caller heard its answer."""

    span_id: str | None
    agent_turn: str | None
    text: str | None
    status: Literal["spoken", "partly_played", "abandoned"] | None
    played_seconds: float | None
    dropped: bool
    drop_link: Literal["guessed from time", "saved parent"] | None
    missing: dict[str, str]
    request: NotRequired[ExchangeDraftRequest]
    output: NotRequired[list[dict[str, object]]]
    trace_url: str | None


class ExchangeAudio(TypedDict):
    """Where a turn sits in the call recording, with an ffmpeg clip command when both ends are known."""

    audio_start_seconds: float | None
    audio_end_seconds: float | None
    audio_channel: int | None
    ffmpeg_command: str | None
    missing: dict[str, str]


class ExchangeCaller(ExchangeAudio):
    """The caller's turn: the words speech-to-text heard and the history lines for it."""

    span_id: str
    final_transcripts: list[str]
    history: list[ExchangeHistoryLine]


class ExchangeTtsRequest(TypedDict):
    """One text-to-speech request made for an agent turn."""

    span_id: str | None
    text: str | None
    missing: dict[str, str]


class ExchangeAgentTurn(ExchangeAudio):
    """One agent reply in the exchange, with what the caller heard and each timing stage."""

    span_id: str
    status: Literal["spoken", "partly_played", "abandoned"] | None
    played_seconds: float | None
    history: list[ExchangeHistoryLine]
    tts_requests: list[ExchangeTtsRequest]
    timing: ExchangeTiming
    speech_id: str | None
    generation_id: str | None
    trace_url: str


class ExchangeToolReport(TypedDict):
    """What LiveKit's session report recorded for the same tool call."""

    name: str | None
    call_id: str | None
    arguments: object
    result: object


class ExchangeTool(TypedDict):
    """One tool call tied to an exchange, with how it was linked and which values are missing."""

    name: str | None
    call_id: str | None
    arguments: object
    result: object
    report: ExchangeToolReport | None
    missing: dict[str, str]
    span_id: str | None
    turn_span_id: str | None
    is_error: bool
    link: Literal["saved parent", "guessed from time", "overlaps in time"]
    time_unix_nano: str | None
    trace_url: str | None


class ExchangeLog(TypedDict):
    """One log record placed in an exchange, with how it was linked."""

    link: Literal["saved span", "guessed from time"]
    record: dict[str, object]


class CallExchange(TypedDict):
    """One caller turn and the agent replies, tools and logs that belong to it."""

    exchange_id: str
    caller: ExchangeCaller | None
    in_history: bool | None
    link_to_caller: Literal["guessed from time"] | None
    agent_turns: list[ExchangeAgentTurn]
    drafts: list[ExchangeDraft]
    dropped_drafts: int
    tools: list[ExchangeTool]
    logs: list[ExchangeLog]
    unlinked_history: list[ExchangeHistoryLine]
    start_seconds: float | None
    end_seconds: float | None
    timing: ExchangeTiming
    missing: dict[str, str]
    flags: list[str]
    trace_url: str


class ExchangesAnswer(TypedDict):
    """The JSON answer of the exchanges read: a list of exchanges, plus a reason when the call has none."""

    exchanges: list[CallExchange]
    missing: NotRequired[dict[str, str]]


def _start(span: dict) -> int | None:
    return timestamp_nano(span.get("start_time_unix_nano"))


def _end(span: dict) -> int | None:
    return timestamp_nano(span.get("end_time_unix_nano"))


def _span_order(span: dict) -> tuple:
    start = _start(span)
    return start is None, start or 0, span["name"] != _CALLER, span.get("span_id_hex") or ""


@dataclass
class _Exchange:
    anchor: dict
    caller: dict | None
    turns: list[dict] = field(default_factory=list)
    logs: list[dict] = field(default_factory=list)
    tools: list[dict] = field(default_factory=list)
    unlinked_history: list[dict] = field(default_factory=list)

    @property
    def exchange_id(self) -> str:
        return self.anchor["span_id_hex"]

    @property
    def end(self) -> int | None:
        return max((end for span in (self.anchor, *self.turns) if (end := _end(span)) is not None), default=None)


def _has_transcript(span: dict) -> bool:
    fields = span["_normalized"]
    return bool(fields.get("final_transcript") or fields.get("transcript"))


def _silent_callers(spans: list[dict]) -> set[str]:
    """Caller turns where speech-to-text wrote nothing, in a call that records transcripts.

    LiveKit opens a ``user_turn`` when it hears speech, and noise can end one
    with no transcript. Such a turn keeps its own exchange, but it is not the
    question a following reply answers. A voice agent with ``allow_pii=False``
    records no transcript at all, so then no turn can be told apart as noise.
    """
    callers = [span for span in spans if span["name"] == _CALLER and span.get("span_id_hex")]
    if not any(_has_transcript(span) for span in callers):
        return set()
    return {span["span_id_hex"] for span in callers if not _has_transcript(span)}


def _is_anchor(exchange: _Exchange, silent: set[str]) -> bool:
    return _start(exchange.anchor) is not None and (
        exchange.caller is None or exchange.caller["span_id_hex"] not in silent
    )


def _group_turns(spans: list[dict], silent: set[str]) -> tuple[list[_Exchange], dict[str, _Exchange]]:
    exchanges, owners = [], {}
    caller_exchange = None
    for span in spans:
        span_id = span.get("span_id_hex")
        if not span_id:
            continue
        if span["name"] == _CALLER:
            exchange = _Exchange(span, span)
            exchanges.append(exchange)
            if _is_anchor(exchange, silent):
                caller_exchange = exchange
        elif span["_normalized"]["is_reply"]:
            exchange = caller_exchange if _start(span) is not None else None
            if exchange is None:
                exchange = _Exchange(span, None)
                exchanges.append(exchange)
            exchange.turns.append(span)
        else:
            continue
        owners[span_id] = exchange
    return exchanges, owners


def _by_time(anchors: list[_Exchange], starts: list[int], stamp: int | None, call_end: int | None) -> _Exchange | None:
    if stamp is None or (call_end is not None and stamp > call_end):
        return None
    index = bisect_right(starts, stamp) - 1
    return anchors[index] if index >= 0 else None


def _place_history(
    history: list[dict], spans: dict[str, dict], owners: dict[str, _Exchange],
    anchors: list[_Exchange], starts: list[int], end: int | None,
) -> dict[str, list[dict]]:
    by_turn = defaultdict(list)
    for message in history:
        links = [span_id for span_id in message["span_ids"] if span_id in owners]
        if links:
            by_turn[links[0]].append({**message, "link": "matched transcript"})
            continue
        # A history message can differ from its trace text. Match a speech
        # start only if it falls in exactly one turn by the same speaker.
        speech = timestamp_nano(message.get("speech_start_time_unix_nano"))
        role = message["role"]
        candidates = [
            span_id for span_id in owners
            if speech is not None
            and (spans[span_id]["name"] == _CALLER) == (role == "user")
            and (start := _start(spans[span_id])) is not None
            and (stop := _end(spans[span_id])) is not None
            and start <= speech <= stop
        ]
        if len(candidates) == 1:
            by_turn[candidates[0]].append({**message, "link": "guessed from time"})
        elif exchange := _by_time(anchors, starts, speech or timestamp_nano(message["timestamp"]), end):
            exchange.unlinked_history.append({**message, "link": "guessed from time; no matching turn"})
    return by_turn


def _place_tools(
    spans: list[dict], events: list[dict], owners: dict[str, _Exchange], ancestry: dict[str, str | None],
    anchors: list[_Exchange], starts: list[int], end: int | None,
) -> None:
    report_tools = {
        event["span"]["_normalized"]["tool_call_id"]: event
        for event in events
        if event["span"]["_normalized"].get("tool_call_id")
    }
    linked_calls = set()
    for span in spans:
        if span["name"] != "function_tool":
            continue
        span_id = span.get("span_id_hex")
        fields = span["_normalized"]
        call_id = fields.get("tool_call_id")
        report_event = report_tools.get(call_id)
        if report_event is not None:
            linked_calls.add(call_id)
        start, stop = _start(span), _end(span)
        owner = owners.get(ancestry.get(span_id))
        exchange = owner or _by_time(anchors, starts, start, end)
        report_fields = report_event["span"]["_normalized"] if report_event else {}
        evidence = _tool_fields(fields, report_fields) | {
            "span_id": span_id, "turn_span_id": ancestry.get(span_id), "timestamp": str(start) if start else None,
            "is_error": fields["is_error"] or report_fields.get("is_error", False),
        }
        if exchange is not None:
            exchange.tools.append({**evidence, "link": "saved parent" if owner else "guessed from time"})
        if start is not None and stop is not None:
            for overlap in anchors[bisect_right(starts, start):bisect_right(starts, stop - 1)]:
                if overlap is not exchange:
                    overlap.tools.append({**evidence, "link": "overlaps in time"})

    for event in events:
        fields = event["span"]["_normalized"]
        if fields["category"] != "tool" or fields.get("tool_call_id") in linked_calls:
            continue
        timestamp = timestamp_nano(event["timestamp"])
        if exchange := _by_time(anchors, starts, timestamp, end):
            exchange.tools.append({
                **_tool_fields({}, fields), "span_id": None, "turn_span_id": None, "link": "guessed from time",
                "timestamp": str(timestamp), "is_error": fields["is_error"],
            })


def _tool_fields(trace: dict, report: dict) -> dict:
    fields = {"name": "tool_name", "call_id": "tool_call_id", "arguments": "tool_arguments", "result": "tool_output"}
    values = {
        name: trace.get(key) if trace.get(key) is not None else report.get(key)
        for name, key in fields.items()
    }
    return {
        **values,
        "report": {name: report.get(key) for name, key in fields.items()} if report else None,
        "missing": {key: "not recorded" for key, value in values.items() if value is None},
    }


def _place_logs(
    logs: list[dict], owners: dict[str, _Exchange], ancestry: dict[str, str | None],
    anchors: list[_Exchange], starts: list[int], end: int | None,
) -> None:
    for log in logs:
        span_id = log.get("span_id_hex")
        owner = owners.get(ancestry.get(span_id)) if isinstance(span_id, str) else None
        if owner is not None:
            owner.logs.append({"link": "saved span", "record": log})
            continue
        for key in ("time_unix_nano", "observed_time_unix_nano"):
            try:
                stamp = timestamp_nano(log.get(key))
            except ValueError:
                continue
            if stamp is not None:
                if exchange := _by_time(anchors, starts, stamp, end):
                    exchange.logs.append({"link": "guessed from time", "record": log})
                break


def _index_timings(points: list[ReplyMeasurement], history: dict[str, list[dict]]) -> dict[str, ReplyMeasurement]:
    indexed = {point.span_id: point for point in reversed(points) if point.span_id}
    ids_by_time = defaultdict(set)
    for turn_id, messages in history.items():
        for message in messages:
            if message["role"] == "assistant":
                ids_by_time[timestamp_nano(message["timestamp"])].add(turn_id)
    for point in points:
        if not point.span_id and point.timestamp_nano is not None:
            ids = ids_by_time.get(point.timestamp_nano, ())
            if len(ids) == 1:
                indexed.setdefault(next(iter(ids)), point)
    return indexed


def _delay(caller: dict | None, turn: dict | None, history: list[dict], key: str) -> float | None:
    # LiveKit copies caller timing to the replying span. Prefer the original,
    # then use one copy, never add two values for the same stage. /metrics uses
    # the same order: the caller's span, the reply's copy, then the report,
    # where LiveKit keeps these delays on the caller's history entry.
    for span in (caller, turn):
        value = milliseconds((span or {}).get("_normalized", {}).get(f"{key}_seconds"))
        if value is not None:
            return value
    return next((value for item in history if (value := milliseconds(item["metrics"].get(key))) is not None), None)


def _timing(
    caller: dict | None, turn: dict | None, children: list[dict], drafts: list[dict],
    history: list[dict], point: ReplyMeasurement | None, caller_history: list[dict] = (),
) -> tuple[dict, dict]:
    report_history = [*caller_history, *history]
    transcription = _delay(caller, turn, report_history, "transcription_delay")
    endpointing = _delay(caller, turn, report_history, "end_of_turn_delay")
    extra_wait = endpointing - transcription if endpointing is not None and transcription is not None else None
    request_id = next((draft["span_id"] for draft in reversed(drafts) if draft["played"] in ("full", "part")), None)
    request = next((span for span in children if request_id and span.get("span_id_hex") == request_id), None)
    model = milliseconds(request["_normalized"].get("ttfb_seconds")) if request else None
    request_start = _start(request) if request else None
    first_audio = next((
        value for span in children if span["name"] == "tts_request"
        if request_start is None or ((tts_start := _start(span)) is not None and tts_start >= request_start)
        if (value := milliseconds(span["_normalized"].get("ttfb_seconds"))) is not None
    ), None)
    if len(history) == 1:
        # Node metrics in history refer to the played reply, even if a request
        # span was not captured. They are still measured values.
        metrics = history[0]["metrics"]
        if model is None:
            model = milliseconds(metrics.get("llm_node_ttft"))
        if first_audio is None:
            first_audio = milliseconds(metrics.get("tts_node_ttfb"))
    total = point.latency_ms if point else None
    parts = transcription, extra_wait, model, first_audio
    measured = point is not None and point.source != "estimate"
    overhead = None
    if measured and all(part is not None and part >= 0 for part in parts):
        overhead = total - sum(parts)
    timing = {
        "transcription_delay_ms": transcription,
        "extra_end_of_turn_wait_ms": extra_wait if extra_wait is not None and extra_wait >= 0 else None,
        "model_first_output_ms": model,
        "first_audio_ms": first_audio,
        "other_overhead_ms": round(max(0, overhead), 6) if overhead is not None and overhead >= -1e-6 else None,
        "total_ms": total,
        "total_source": ("estimated" if point.source == "estimate" else "measured") if point else None,
    }
    missing = {key: "LiveKit recorded no usable value" for key, value in timing.items() if value is None}
    if timing["extra_end_of_turn_wait_ms"] is None:
        missing["extra_end_of_turn_wait_ms"] = "end-of-turn and transcription delays must both be available and consistent"
    if timing["other_overhead_ms"] is None:
        missing["other_overhead_ms"] = (
            "the timing parts overlap or exceed the total" if overhead is not None
            else "a measured total and every timing part are needed"
        )
    return timing, missing


def _audio(message: dict) -> dict:
    return {key: message[key] for key in (*_AUDIO_FIELDS, "missing")}


def read_exchanges(
    session: Session, repository: ReplayRepository, *, from_seconds: float | None = None,
    to_seconds: float | None = None, exchange_id: str | None = None, link_origin: str = "",
) -> dict:
    """Read a call snapshot. Range bounds are trace-relative seconds, end exclusive.

    ``link_origin`` prefixes replay links for a client outside the browser.
    """
    spans = unique_spans(session.get_spans())
    adapter = get_adapter(spans)
    if adapter.get_platform() != "livekit":
        return {"exchanges": [], "missing": {"exchanges": "exchanges are only available for LiveKit"}}
    normalized = adapter.normalize_spans(spans)
    spans = sorted(normalized, key=_span_order)
    origin, end = trace_bounds(spans)
    silent = _silent_callers(spans)
    exchanges, owners = _group_turns(spans, silent)
    # Logs, tools and history are placed by time only after a turn with words.
    anchors = [exchange for exchange in exchanges if _is_anchor(exchange, silent)]
    starts = [_start(exchange.anchor) for exchange in anchors]
    wanted = [
        exchange for exchange in exchanges
        if (exchange_id is None or exchange.exchange_id == exchange_id)
        and (from_seconds is None or ((last := _seconds(origin, exchange.end)) is not None and last >= from_seconds))
        and (to_seconds is None or (
            (first := _seconds(origin, _start(exchange.anchor))) is not None and first < to_seconds
        ))
    ]
    if not wanted:
        return {"exchanges": []}

    by_id = {span["span_id_hex"]: span for span in spans if span.get("span_id_hex")}
    ancestry = span_ancestry(spans, set(owners))
    children = defaultdict(list)
    for span in spans:
        span_id = span.get("span_id_hex")
        owner = ancestry.get(span_id) or ancestry.get(span.get("parent_span_id_hex"))
        if owner and span_id != owner:
            children[owner].append(span)

    report = session.livekit_report()
    trace, history = conversation_messages(normalized, report)
    history_by_turn = _place_history(history, by_id, owners, anchors, starts, end)
    missing_from_history = {
        message["span_ids"][0] for message in transcript_messages(trace, history) if history
        and message.get("turn_status") == NOT_IN_HISTORY and message["span_ids"]
    }
    trace_by_turn = {message["span_ids"][0]: message for message in trace if message["span_ids"]}
    metrics = Metrics(normalized, report_messages=history)
    totals = _index_timings(metrics.estimated_reply_measurements(), history_by_turn)
    totals.update(_index_timings(metrics.reply_measurements(), history_by_turn))
    events = report_events(report) if report else []
    _place_tools(spans, events, owners, ancestry, anchors, starts, end)
    _place_logs(session.replay_logs(), owners, ancestry, anchors, starts, end)

    audio_messages = {}
    wanted_ids = {item.exchange_id for item in wanted}
    for turn_id, exchange in owners.items():
        if exchange.exchange_id not in wanted_ids:
            continue
        report_message_list = history_by_turn.get(turn_id, [])
        span = by_id[turn_id]
        message = report_message_list[0] if len(report_message_list) == 1 else trace_by_turn.get(turn_id, {})
        audio_messages[turn_id] = {
            "role": "user" if span["name"] == _CALLER else "assistant",
            "span_ids": [turn_id], **message,
            "turn_status": agent_turn_status(span) if span["name"] != _CALLER else None,
        }
        if not audio_messages[turn_id]["span_ids"]:
            audio_messages[turn_id]["span_ids"] = [turn_id]
    add_recording_timing(session, repository, spans, list(audio_messages.values()), livekit=True)

    return {"exchanges": [
        _record(exchange, session.session_id, origin, children, history_by_turn, missing_from_history,
                totals, audio_messages, link_origin, silent)
        for exchange in wanted
    ]}


def _seconds(origin: int | None, stamp: int | None) -> float | None:
    ms = elapsed_ms(origin, stamp)
    return ms / 1000 if ms is not None else None


def _record(
    exchange: _Exchange, session_id: str, origin: int | None, children: dict, history: dict,
    missing_from_history: set[str], totals: dict, audio: dict, link_origin: str, silent: set[str],
) -> dict:
    def link(span_id: str | None) -> str | None:
        return link_origin + span_trace_url(session_id, span_id) if span_id else None

    caller = exchange.caller
    caller_record = in_history = None
    caller_history = []
    missing = {}
    if caller is not None:
        caller_id = caller["span_id_hex"]
        caller_history = history.get(caller_id, [])
        in_history = True if caller_history else False if caller_id in missing_from_history else None
        transcript = caller["_normalized"].get("final_transcript")
        caller_record = {
            **_audio(audio[caller_id]), "span_id": caller_id,
            "final_transcripts": [transcript] if transcript else [], "history": caller_history,
        }
        if not transcript:
            caller_record["missing"]["final_transcripts"] = "not recorded"
        if in_history is None:
            missing["in_history"] = "no matching history evidence"
    else:
        missing["caller"] = "no preceding caller turn was linked"

    agents, drafts = [], []
    dropped = 0
    for span in exchange.turns:
        turn_id = span["span_id_hex"]
        steps = children.get(turn_id, [])
        turn_history = history.get(turn_id, [])
        status = agent_turn_status(span)
        point = totals.get(turn_id)
        played = "no" if status == ABANDONED else "part" if status == PARTLY_PLAYED else None
        # Model text alone is not speech: a turn can write a goodbye and end the
        # call with a tool. Count a timing, a history entry or a speaking span.
        if played is None and (
            point or turn_history
            or any(child["_normalized"].get("speaking_role") == "assistant" for child in steps)
        ):
            played = "full"
        turn_drafts = draft_records(span, steps, playout=played)
        for draft in turn_drafts:
            draft["trace_url"] = link(draft["span_id"])
        drafts.extend(turn_drafts)
        dropped += dropped_draft_count(turn_drafts)
        tts = [{
            "span_id": child.get("span_id_hex"),
            "text": child["_normalized"].get("tts_input_text"),
            "missing": {} if child["_normalized"].get("tts_input_text") is not None else {"text": "not recorded"},
        } for child in steps if child["name"] == "tts_request"]
        timing, timing_missing = _timing(caller, span, steps, turn_drafts, turn_history, point, caller_history)
        timing_missing.update(audio[turn_id]["missing"])
        if played is None:
            timing_missing["played"] = "no speech evidence"
        played_ms = milliseconds(span["_normalized"].get("playout_position_seconds")) if played == "part" else None
        agents.append({
            **_audio(audio[turn_id]), "span_id": turn_id, "played": played,
            "played_seconds": played_ms / 1000 if played_ms is not None else None,
            "history": turn_history, "tts_requests": tts, "timing": timing, "missing": timing_missing,
            "speech_id": span["_normalized"].get("speech_id"), "generation_id": span["_normalized"].get("generation_id"),
            "trace_url": link(turn_id),
        })

    # LiveKit times the first speech after the caller, which may be a short
    # filler before the answer. Take the played turn that carries the reply's
    # time, as /metrics does, and otherwise the first one that played.
    played_turns = [turn for turn in agents if turn["played"] in ("full", "part")]
    reply = next(
        (turn for turn in played_turns if turn["timing"]["total_ms"] is not None),
        played_turns[0] if played_turns else None,
    )
    if reply is None:
        timing, timing_missing = _timing(caller, None, [], [], [], None, caller_history)
    else:
        timing = reply["timing"]
        timing_missing = {key: value for key, value in reply["missing"].items() if key in timing}
    flags = []
    if drafts:
        dropped_text = f", {dropped} dropped" if dropped else ""
        flags.append(
            f"{len(drafts)} drafts, {sum(draft['played'] in ('full', 'part') for draft in drafts)} played{dropped_text}"
        )
    spoke = caller is not None and caller["span_id_hex"] not in silent
    if caller is not None and not spoke:
        flags.append("no caller transcript")
    if spoke and reply and timing["total_source"] != "measured":
        flags.append("reply not timed by LiveKit")
    if spoke and not reply:
        flags.append("no reply recorded as played")
    tools = sorted(exchange.tools, key=lambda tool: int(tool["timestamp"] or 0))
    for tool in tools:
        tool["time_unix_nano"] = tool.pop("timestamp")
        tool["trace_url"] = link(tool["span_id"])
    # Out: the same status words as the analysis API's turns and the transcript.
    for item in (*agents, *drafts):
        item["status"] = _STATUS.get(item.pop("played"))
        if "played" in item["missing"]:
            item["missing"]["status"] = item["missing"].pop("played")
    if caller_record is not None:
        caller_record["history"] = _history_lines(caller_record["history"])
    for turn in agents:
        turn["history"] = _history_lines(turn["history"])
    return {
        "exchange_id": exchange.exchange_id, "caller": caller_record, "in_history": in_history,
        "link_to_caller": "guessed from time" if caller is not None and agents else None,
        "agent_turns": agents, "drafts": drafts, "dropped_drafts": dropped, "tools": tools,
        "logs": exchange.logs, "unlinked_history": _history_lines(exchange.unlinked_history),
        "start_seconds": _seconds(origin, _start(exchange.anchor)), "end_seconds": _seconds(origin, exchange.end),
        "timing": timing, "missing": {**missing, **timing_missing}, "flags": flags,
        "trace_url": link(exchange.exchange_id),
    }


def _history_lines(messages: list[dict]) -> list[dict]:
    """What the session report's history kept, without the report's internal fields."""
    return [{"role": item["role"], "content": item["content"], "link": item["link"]} for item in messages]
