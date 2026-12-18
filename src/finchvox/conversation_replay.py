"""Read transcript messages and locate their speech in the saved recording."""

from collections import defaultdict
from typing import Literal, NotRequired, TypedDict

from loguru import logger
from obstore.exceptions import BaseError

from finchvox.adapters import get_adapter
from finchvox.conversation import ABANDONED, Conversation
from finchvox.livekit_report import (
    report_events,
    report_messages,
    timestamp_to_unix_nano,
    with_caller_turns_missing_from_history,
    with_unheard_agent_turns,
)
from finchvox.recording_store import Recording
from finchvox.session import Session
from finchvox.session_repository import ReplayRepository
from finchvox.trace_fields import (
    session_url,
    span_trace_url,
    timestamp_nano,
    trace_bounds,
    unique_spans,
)

_CHANNELS = {"user": 0, "assistant": 1}
_NANOS_PER_SECOND = 1_000_000_000
_CLIP_PADDING = 0.25


class TranscriptMissing(TypedDict):
    """Why a line's audio field is empty: one plain-English reason per field that could not be filled."""

    audio_channel: NotRequired[str]
    audio_start_seconds: NotRequired[str]
    audio_end_seconds: NotRequired[str]
    ffmpeg_command: NotRequired[str]


class TranscriptLine(TypedDict):
    """One turn of the call transcript, as the transcript HTTP and MCP routes return it."""

    role: Literal["user", "assistant"]
    content: str
    turn_status: Literal["spoken", "partly_played", "not_in_history"] | None
    start_seconds: float | None
    approximate: bool
    audio_start_seconds: float | None
    audio_end_seconds: float | None
    audio_channel: int | None
    ffmpeg_command: str | None
    span_ids: list[str]
    trace_url: str
    missing: TranscriptMissing


class Transcript(TypedDict):
    """The answer of GET /api/v1/sessions/{id}/transcript: the call's transcript lines."""

    lines: list[TranscriptLine]


def read_conversation(session: Session, repository: ReplayRepository, *, include_speech_times: bool = False) -> dict:
    spans = unique_spans(session.get_spans())
    adapter = get_adapter(spans)
    normalized = adapter.normalize_spans(spans)
    report = session.livekit_report()
    trace_messages, history = conversation_messages(normalized, report)
    if history:
        messages = transcript_messages(trace_messages, history)
        events = report_events(report)
        source = "livekit_session_report"
    else:
        messages, events, source = trace_messages, [], "opentelemetry"

    if messages:
        add_recording_timing(
            session, repository, normalized, messages,
            livekit=adapter.get_platform() == "livekit", include_speech_times=include_speech_times,
        )
    return {"messages": messages, "events": events, "source": source}


def conversation_messages(spans: list[dict], report: dict | None) -> tuple[list[dict], list[dict]]:
    trace = Conversation(spans).to_dict_list()
    return trace, report_messages(report, trace) if report else []


def transcript_messages(trace: list[dict], history: list[dict]) -> list[dict]:
    messages = with_caller_turns_missing_from_history(history, trace)
    return with_unheard_agent_turns(messages, trace)


def add_recording_timing(
    session: Session, repository: ReplayRepository, spans: list[dict], messages: list[dict], *, livekit: bool,
    include_speech_times: bool = False,
) -> None:
    recording = session.finalized_recording() if livekit else None
    origin = repository.trace_recording_start(session) if livekit else None
    _add_audio_timing(messages, spans, livekit, recording, origin, include_speech_times=include_speech_times)


def is_stereo_opus(prefix: bytes) -> bool:
    # RFC 7845: the only packet on the first Ogg page is the Opus ID header.
    if len(prefix) < 28 or not prefix.startswith(b"OggS\x00\x02"):
        return False
    packet_start = 27 + prefix[26]
    lacing = prefix[27:packet_start]
    if not lacing or packet_start > len(prefix):
        return False
    if lacing[-1] == 255 or any(size != 255 for size in lacing[:-1]):
        return False
    packet_end = packet_start + sum(lacing)
    packet = prefix[packet_start:packet_end]
    return (
        packet_end <= len(prefix)
        and len(packet) >= 19
        and packet.startswith(b"OpusHead")
        and 0 < packet[8] < 16
        and packet[9] == 2
        # Family 0 is the recorder's normal left/right layout. A custom
        # mapping can reorder or duplicate channels, even with stereo output.
        and packet[18] == 0
    )


def _recording_reasons(
    livekit: bool, recording: Recording | None, origin: int | None,
) -> tuple[str | None, str | None]:
    """Reasons the offsets and the speaker channel, respectively, are unavailable."""
    if not livekit:
        reason = "recording alignment is only available for LiveKit"
        return reason, reason
    if recording is None:
        reason = "no finalized recording is available"
        return reason, reason
    try:
        prefix = recording.read_prefix(512)
    except FileNotFoundError:
        reason = "no finalized recording is available"
        return reason, reason
    except (BaseError, OSError):
        logger.exception("Could not read the recording header for the transcript")
        reason = "recording storage could not be read"
        return reason, reason
    if not prefix:
        reason = "the recording is empty"
        return reason, reason

    return (
        None if origin is not None else "the recording's start time is unknown",
        None if is_stereo_opus(prefix) else "the recording has no standard stereo Ogg Opus channel layout",
    )


def _speaking_bounds(spans: list[dict]) -> dict[tuple[str, str], list[tuple[int, int]]]:
    parents = {span["span_id_hex"]: span.get("parent_span_id_hex") for span in spans if span.get("span_id_hex")}
    by_span = defaultdict(list)
    for span in spans:
        role = span["_normalized"].get("speaking_role")
        if not role:
            continue
        start = timestamp_nano(span.get("start_time_unix_nano"))
        end = timestamp_nano(span.get("end_time_unix_nano"))
        if start is None or end is None or end <= start:
            continue
        # A turn may contain several speech segments. Use saved ancestry, never
        # the nearest unrelated span or the full turn (which includes waiting).
        span_id = span.get("span_id_hex")
        seen = set()
        while span_id and span_id not in seen:
            seen.add(span_id)
            by_span[span_id, role].append((start, end))
            span_id = parents.get(span_id)
    return by_span


def _speech_times(message: dict, speaking: dict) -> tuple[int | None, int | None]:
    if message.get("source") == "livekit_session_report":
        metrics = message["metrics"]
        return (
            timestamp_nano(timestamp_to_unix_nano(metrics.get("started_speaking_at"))),
            timestamp_nano(timestamp_to_unix_nano(metrics.get("stopped_speaking_at"))),
        )
    spans = [
        times for span_id in message["span_ids"]
        for times in speaking.get((span_id, message["role"]), ())
    ]
    if not spans:
        return None, None
    return min(start for start, _ in spans), max(end for _, end in spans)


def _add_audio_timing(
    messages: list[dict], spans: list[dict], livekit: bool,
    recording: Recording | None, origin: int | None, *, include_speech_times: bool = False,
) -> None:
    offset_reason, channel_reason = _recording_reasons(livekit, recording, origin)
    speaking = _speaking_bounds(spans) if livekit and (offset_reason is None or include_speech_times) else {}
    for message in messages:
        missing = {}
        channel = _CHANNELS[message["role"]] if channel_reason is None else None
        if channel_reason is not None:
            missing["audio_channel"] = channel_reason
        start = end = None
        begin, stop = _speech_times(message, speaking) if include_speech_times or offset_reason is None else (None, None)
        if include_speech_times and begin is not None:
            message["speech_start_time_unix_nano"] = str(begin)
        if offset_reason is not None:
            missing.update(audio_start_seconds=offset_reason, audio_end_seconds=offset_reason)
        elif message.get("turn_status") == ABANDONED:
            reason = "the draft never played"
            missing.update(audio_start_seconds=reason, audio_end_seconds=reason)
        else:
            for field, boundary, stamp in (
                ("audio_start_seconds", "start", begin), ("audio_end_seconds", "end", stop),
            ):
                if stamp is None:
                    missing[field] = f"speech {boundary} was not recorded"
                elif stamp < origin:
                    missing[field] = f"speech {boundary} precedes the recording"
            if begin is not None and stop is not None and stop <= begin:
                missing["audio_end_seconds"] = "speech end is not after speech start"
            if "audio_start_seconds" not in missing:
                start = (begin - origin) / _NANOS_PER_SECOND
            if "audio_end_seconds" not in missing:
                end = (stop - origin) / _NANOS_PER_SECOND

        command = None
        if start is not None and end is not None:
            seek = max(0, start - _CLIP_PADDING)
            duration = end + _CLIP_PADDING - seek
            channel_filter = f' -af "pan=mono|c0=c{channel}"' if channel is not None else ""
            command = f'ffmpeg -ss {seek:.3f} -i "<recording>" -t {duration:.3f}{channel_filter} turn.wav'
        else:
            missing["ffmpeg_command"] = "both recording offsets are needed to cut a clip"
        message.update(
            audio_start_seconds=start, audio_end_seconds=end, audio_channel=channel, ffmpeg_command=command,
            missing=missing,
        )


def transcript_lines(
    session: Session, repository: ReplayRepository, *, from_seconds: float | None = None,
    to_seconds: float | None = None, link_origin: str = "",
) -> list[dict]:
    """What the caller and the voice agent said, one line per turn, as HTTP and MCP return it.

    Drafts dropped before they played are left out. ``start_seconds`` counts
    from the call's first trace step and is ``approximate`` when it comes from
    the message time rather than recorded speech; the range is end-exclusive.
    The ``audio_*`` fields count from the start of the recording.
    """
    origin, _ = trace_bounds(session.get_spans())
    lines = []
    for message in read_conversation(session, repository, include_speech_times=True)["messages"]:
        if message.get("turn_status") == ABANDONED:
            continue
        spoken = timestamp_nano(message.get("speech_start_time_unix_nano"))
        stamp = spoken if spoken is not None else timestamp_nano(message.get("timestamp"))
        seconds = (stamp - origin) / _NANOS_PER_SECOND if origin is not None and stamp is not None and stamp >= origin else None
        if from_seconds is not None and (seconds is None or seconds < from_seconds):
            continue
        if to_seconds is not None and (seconds is None or seconds >= to_seconds):
            continue
        span_id = next((span_id for span_id in message["span_ids"] if span_id), None)
        lines.append({
            "role": message["role"], "content": message["content"], "turn_status": message.get("turn_status"),
            "start_seconds": seconds, "approximate": seconds is not None and spoken is None,
            "audio_start_seconds": message["audio_start_seconds"], "audio_end_seconds": message["audio_end_seconds"],
            "audio_channel": message["audio_channel"], "ffmpeg_command": message["ffmpeg_command"],
            "span_ids": [span for span in message["span_ids"] if span],
            "trace_url": link_origin + (
                span_trace_url(session.session_id, span_id) if span_id else session_url(session.session_id)
            ),
            "missing": message["missing"],
        })
    return lines
