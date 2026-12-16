import statistics
from dataclasses import asdict, dataclass, field
from functools import cached_property
from math import isfinite
from typing import Any, Literal

from finchvox.adapters import get_adapter
from finchvox.conversation import ABANDONED, PARTLY_PLAYED, SPOKEN, Conversation
from finchvox.livekit_report import timestamp_to_unix_nano
from finchvox.trace_fields import (
    TURN_STAGE_FIELDS,
    milliseconds,
    span_reply_latency_ms,
    timestamp_nano,
    unique_spans,
)


@dataclass
class TTFBDataPoint:
    timestamp_ms: float
    relative_time_ms: float
    ttfb_ms: float
    span_id: str

    def to_dict(self) -> dict:
        return asdict(self)


@dataclass
class TTFBStats:
    avg_ms: float
    min_ms: float
    max_ms: float
    p50_ms: float
    p95_ms: float
    count: int

    def to_dict(self) -> dict:
        return asdict(self)


@dataclass
class TTFBSeries:
    service: str
    data_points: list[TTFBDataPoint]
    stats: TTFBStats

    def to_dict(self) -> dict:
        return {
            "service": self.service,
            "data_points": [dp.to_dict() for dp in self.data_points],
            "stats": self.stats.to_dict(),
        }


@dataclass
class UserBotLatencyDataPoint:
    timestamp_ms: float
    relative_time_ms: float
    latency_ms: float
    span_id: str

    def to_dict(self) -> dict:
        return asdict(self)


@dataclass
class UserBotLatencySeries:
    data_points: list[UserBotLatencyDataPoint]
    stats: TTFBStats
    reply_count: int | None = None
    # Heard replies only; stats.count counts every LiveKit timing, including a
    # reply that was cut off, like turns with a reply_latency_ms in analysis.
    timed_reply_count: int | None = None
    estimated_points: list[UserBotLatencyDataPoint] = field(default_factory=list)

    def to_dict(self) -> dict:
        return {
            "data_points": [dp.to_dict() for dp in self.data_points],
            "stats": self.stats.to_dict(),
            "reply_count": self.reply_count,
            "timed_reply_count": self.timed_reply_count,
            "estimated_data_points": [dp.to_dict() for dp in self.estimated_points],
        }


@dataclass(frozen=True)
class ReplyMeasurement:
    timestamp_nano: int | None
    latency_ms: float
    span_id: str
    # "estimate" is not a LiveKit measurement; see estimated_reply_measurements().
    source: Literal["span", "livekit_session_report", "estimate"]


class Metrics:
    """Compute compact, UI-friendly latency series from normalized spans.

    The API stays backwards compatible with Pipecat while understanding current
    LiveKit Agents attributes (``lk.response.ttft``, ``lk.response.ttfb`` and
    ``lk.e2e_latency``) through the adapter's normalized representation.
    """

    CATEGORIES = ("stt", "llm", "tts")

    def __init__(
        self,
        spans: list[dict],
        report_messages: list[dict] | None = None,
        usage: list[dict] | None = None,
    ):
        self.spans = spans
        self.report_messages = report_messages or []
        self.usage = usage or []
        self._ttfb_series: dict[str, TTFBSeries] | None = None
        self._user_bot_latency_series: UserBotLatencySeries | None = None

    @cached_property
    def _session_start_nano(self) -> int | None:
        starts = (timestamp_nano(span.get("start_time_unix_nano")) for span in self.spans)
        return min((value for value in starts if value is not None), default=None)

    @property
    def session_start_ms(self) -> float:
        return (self._session_start_nano or 0) / 1_000_000

    @staticmethod
    def _decode_numeric(value: dict[str, Any]) -> float | None:
        for key in ("double_value", "int_value"):
            if key in value:
                try:
                    return float(value[key])
                except (TypeError, ValueError):
                    return None
        return None

    def _get_attribute(self, span: dict, key: str) -> float | None:
        attrs = span.get("attributes", [])
        for attr in attrs:
            if attr.get("key") == key:
                return self._decode_numeric(attr.get("value", {}))
        return None

    def _compute_stats(self, values: list[float]) -> TTFBStats:
        if not values:
            return TTFBStats(avg_ms=0, min_ms=0, max_ms=0, p50_ms=0, p95_ms=0, count=0)

        sorted_vals = sorted(values)
        n = len(sorted_vals)
        p50_idx = int(n * 0.5)
        p95_idx = min(int(n * 0.95), n - 1)

        return TTFBStats(
            avg_ms=statistics.mean(values),
            min_ms=min(values),
            max_ms=max(values),
            p50_ms=sorted_vals[p50_idx],
            p95_ms=sorted_vals[p95_idx],
            count=n,
        )

    def _extract_ttfb_data_point(self, span: dict) -> TTFBDataPoint | None:
        normalized = span.get("_normalized", {})
        ttfb_seconds = normalized.get("ttfb_seconds")
        if ttfb_seconds is None:
            ttfb_seconds = self._get_attribute(span, "metrics.ttfb")
        if ttfb_seconds is None:
            return None

        start_nano = int(span.get("start_time_unix_nano", 0))
        timestamp_ms = start_nano / 1_000_000

        return TTFBDataPoint(
            timestamp_ms=timestamp_ms,
            relative_time_ms=timestamp_ms - self.session_start_ms,
            ttfb_ms=float(ttfb_seconds) * 1000,
            span_id=span.get("span_id_hex", ""),
        )

    @staticmethod
    def _metric_seconds(metrics: dict, *keys: str) -> float | None:
        for key in keys:
            value = metrics.get(key)
            if value is None or isinstance(value, bool):
                continue
            try:
                seconds = float(value)
            except (TypeError, ValueError):
                continue
            # A negative timing is a "not measured" placeholder, such as LiveKit's -1.
            if isfinite(seconds) and seconds >= 0:
                return seconds
        return None

    def _report_span_id(self, message: dict) -> str:
        span_ids = message.get("span_ids") or []
        return span_ids[0] if span_ids else ""

    def _report_ttfb_points(self) -> dict[str, list[TTFBDataPoint]]:
        result: dict[str, list[TTFBDataPoint]] = {c: [] for c in self.CATEGORIES}
        metric_keys = {
            "stt": ("transcription_delay",),
            "llm": ("llm_node_ttft", "llm_ttft"),
            "tts": ("tts_node_ttfb", "tts_ttfb"),
        }
        for message in self.report_messages:
            metrics = message.get("metrics") or {}
            timestamp_ms = float(message.get("timestamp") or 0) / 1_000_000
            if not timestamp_ms:
                continue
            for service, keys in metric_keys.items():
                seconds = self._metric_seconds(metrics, *keys)
                if seconds is None:
                    continue
                result[service].append(
                    TTFBDataPoint(
                        timestamp_ms=timestamp_ms,
                        relative_time_ms=timestamp_ms - self.session_start_ms,
                        ttfb_ms=seconds * 1000,
                        span_id=self._report_span_id(message),
                    )
                )
        return result

    def _collect_data_points(self) -> dict[str, list[TTFBDataPoint]]:
        series: dict[str, list[TTFBDataPoint]] = {c: [] for c in self.CATEGORIES}
        for span in self.spans:
            normalized = span.get("_normalized", {})
            category = normalized.get("category")
            # Hidden spans wrap a visible one carrying the same timing, such as
            # LiveKit's llm_node around llm_request; counting both doubles each point.
            if category not in self.CATEGORIES or normalized.get("hidden"):
                continue
            data_point = self._extract_ttfb_data_point(span)
            if data_point:
                series[category].append(data_point)

        report_series = self._report_ttfb_points()
        for service in self.CATEGORIES:
            if not series[service] and report_series[service]:
                series[service] = report_series[service]
        return series

    def _build_series(self, service: str, data_points: list[TTFBDataPoint]) -> TTFBSeries:
        data_points.sort(key=lambda dp: dp.timestamp_ms)
        stats = self._compute_stats([dp.ttfb_ms for dp in data_points])
        return TTFBSeries(service=service, data_points=data_points, stats=stats)

    def get_ttfb_series(self) -> dict[str, TTFBSeries]:
        if self._ttfb_series is not None:
            return self._ttfb_series

        series = self._collect_data_points()
        result = {
            service: self._build_series(service, data_points)
            for service, data_points in series.items()
            if data_points
        }
        self._ttfb_series = result
        return result

    def _span_reply_measurement(self, span: dict) -> ReplyMeasurement | None:
        latency_ms = span_reply_latency_ms(span)
        if latency_ms is None:
            return None
        return ReplyMeasurement(
            timestamp_nano=timestamp_nano(span.get("start_time_unix_nano")),
            latency_ms=latency_ms,
            span_id=span.get("span_id_hex", ""),
            source="span",
        )

    def _report_reply_measurements(self) -> list[ReplyMeasurement]:
        measurements = []
        for message in self.report_messages:
            metrics = message.get("metrics") or {}
            latency_ms = milliseconds(metrics.get("e2e_latency"))
            if latency_ms is None:
                continue
            measurements.append(
                ReplyMeasurement(
                    timestamp_nano=timestamp_nano(message.get("timestamp")),
                    latency_ms=latency_ms,
                    span_id=self._report_span_id(message),
                    source="livekit_session_report",
                )
            )
        return measurements

    def reply_measurements(self) -> list[ReplyMeasurement]:
        """Use span measurements, falling back to the report for the whole series."""
        measurements = []
        reply_names = get_adapter(self.spans).reply_span_names
        for span in unique_spans(self.spans):
            if span.get("name") not in reply_names:
                continue
            measurement = self._span_reply_measurement(span)
            if measurement is not None:
                measurements.append(measurement)
        return sorted(
            measurements or self._report_reply_measurements(),
            key=lambda measurement: (measurement.timestamp_nano is None, measurement.timestamp_nano or 0),
        )

    def get_user_bot_latency_series(self) -> UserBotLatencySeries | None:
        if self._user_bot_latency_series is not None:
            return self._user_bot_latency_series

        measurements = self.reply_measurements()
        estimated = self._chart_points(self.estimated_reply_measurements())
        if not measurements and not estimated:
            return None
        data_points = self._chart_points(measurements)
        stats = self._compute_stats([point.latency_ms for point in measurements])
        counts = self.livekit_turn_counts()
        self._user_bot_latency_series = UserBotLatencySeries(
            data_points=data_points,
            stats=stats,
            reply_count=counts["replies"] if counts else None,
            timed_reply_count=counts["timed_replies"] if counts else None,
            estimated_points=estimated,
        )
        return self._user_bot_latency_series

    def _chart_points(self, measurements: list[ReplyMeasurement]) -> list[UserBotLatencyDataPoint]:
        """Measurements that can be placed on the chart; those without a time are left out."""
        origin = self._session_start_nano
        if origin is None:
            return []
        return [
            UserBotLatencyDataPoint(
                timestamp_ms=measurement.timestamp_nano / 1_000_000,
                relative_time_ms=(measurement.timestamp_nano - origin) / 1_000_000,
                latency_ms=measurement.latency_ms,
                span_id=measurement.span_id,
            )
            for measurement in measurements
            if measurement.timestamp_nano is not None
        ]

    def livekit_turn_counts(self) -> dict[str, int] | None:
        """Caller and agent turns by what the caller heard, from the LiveKit turn spans.

        A *reply* is a spoken agent turn after the caller first spoke, so the
        greeting is not one. ``timed_replies`` counts the replies that carry
        LiveKit's end-to-end timing, over the same set, so the two can be
        compared. LiveKit leaves the timing out when a reply restarted because
        more caller speech arrived. ``None`` without LiveKit turn spans.
        """
        spans = unique_spans(self.spans)
        agent_turns = {span.get("span_id_hex"): span for span in spans if span.get("name") == "agent_turn"}
        if not agent_turns:
            return None
        counts = {"caller": 0, SPOKEN: 0, PARTLY_PLAYED: 0, ABANDONED: 0,
                  "without_speech": 0, "replies": 0, "timed_replies": 0}
        caller_spoke = False
        spoken_turns = set()
        for message in Conversation(spans).get_messages():
            if message.role == "user":
                counts["caller"] += 1
                caller_spoke = True
                continue
            turn = agent_turns.get(message.span_ids[0] if message.span_ids else None)
            if turn is None:
                continue
            spoken_turns.add(turn.get("span_id_hex"))
            counts[message.turn_status] += 1
            if caller_spoke and message.turn_status == SPOKEN:
                counts["replies"] += 1
                if span_reply_latency_ms(turn) is not None:
                    counts["timed_replies"] += 1
        counts["without_speech"] = len(agent_turns) - len(spoken_turns)
        return counts

    def estimated_reply_measurements(self) -> list[ReplyMeasurement]:
        """Reply times LiveKit left out, estimated from its speech timestamps.

        For a spoken reply with no ``e2e_latency``, the estimate runs from the
        last moment the caller stopped speaking since the previous reply to when
        the agent started speaking. Both times come from the session report.
        Replay and analysis keep the estimates apart from the measured series
        and its stats.
        """
        estimates = []
        caller_stops: list[int] = []
        for message in self.report_messages:
            metrics = message.get("metrics") or {}
            if message.get("role") == "user":
                if stopped := timestamp_to_unix_nano(metrics.get("stopped_speaking_at")):
                    caller_stops.append(stopped)
                continue
            last_stop = max(caller_stops, default=None)
            caller_stops = []
            if last_stop is None or milliseconds(metrics.get("e2e_latency")) is not None:
                continue
            started = timestamp_to_unix_nano(metrics.get("started_speaking_at"))
            if started <= last_stop:
                continue
            estimates.append(ReplyMeasurement(
                timestamp_nano=timestamp_nano(message.get("timestamp")),
                latency_ms=(started - last_stop) / 1_000_000,
                span_id=self._report_span_id(message),
                source="estimate",
            ))
        return estimates

    def _turn_delay_spans(self, normalized_key: str) -> list[dict]:
        """Spans carrying ``normalized_key``, one per user turn.

        LiveKit puts the transcription and end-of-turn delays on the user turn and
        copies them onto the agent turn that answers it. The user turn is the one
        to count, since it exists even when the agent does not answer; agent turns
        are used only when no user turn has the value.
        """
        carrying = [
            span for span in self.spans
            if span.get("_normalized", {}).get(normalized_key) is not None
        ]
        user_turns = [span for span in carrying if span.get("name") == "user_turn"]
        return user_turns or carrying

    def _livekit_turn_breakdown(self) -> dict[str, dict]:
        result: dict[str, dict] = {}
        origin = self._session_start_nano
        for label, (normalized_key, _) in TURN_STAGE_FIELDS.items():
            points = []
            values_ms = []
            for span in self._turn_delay_spans(normalized_key):
                value_ms = milliseconds(span["_normalized"][normalized_key])
                if value_ms is None:
                    continue
                values_ms.append(value_ms)
                start_nano = timestamp_nano(span.get("start_time_unix_nano"))
                if start_nano is None or origin is None:
                    continue
                points.append(
                    {
                        "timestamp_ms": start_nano / 1_000_000,
                        "relative_time_ms": (start_nano - origin) / 1_000_000,
                        "latency_ms": value_ms,
                        "span_id": span.get("span_id_hex", ""),
                    }
                )
            if values_ms:
                result[label] = {
                    "data_points": points,
                    "stats": self._compute_stats(values_ms).to_dict(),
                }

        report_mapping = {
            "transcription": "transcription_delay",
            "endpointing": "end_of_turn_delay",
            "turn_hook": "on_user_turn_completed_delay",
            "playback": "playback_latency",
        }
        for label, metric_key in report_mapping.items():
            if label in result:
                continue
            points = []
            values_ms = []
            for message in self.report_messages:
                metrics = message.get("metrics") or {}
                value_ms = milliseconds(metrics.get(metric_key))
                if value_ms is None:
                    continue
                values_ms.append(value_ms)
                start_nano = timestamp_nano(message.get("timestamp"))
                if start_nano is None or origin is None:
                    continue
                points.append(
                    {
                        "timestamp_ms": start_nano / 1_000_000,
                        "relative_time_ms": (start_nano - origin) / 1_000_000,
                        "latency_ms": value_ms,
                        "span_id": self._report_span_id(message),
                    }
                )
            if values_ms:
                result[label] = {
                    "data_points": points,
                    "stats": self._compute_stats(values_ms).to_dict(),
                }
        return result

    def get_event_loop_blocks(self) -> list[dict]:
        """Moments the agent's event loop was blocked, a common cause of latency spikes."""
        blocks = []
        for span in self.spans:
            if span.get("name") != "event_loop_blocked":
                continue
            normalized = span.get("_normalized", {})
            duration = normalized.get("blocking_duration_seconds")
            if duration is None:
                continue
            timestamp_ms = int(span.get("start_time_unix_nano", 0)) / 1_000_000
            blocks.append(
                {
                    "timestamp_ms": timestamp_ms,
                    "relative_time_ms": timestamp_ms - self.session_start_ms,
                    "duration_ms": duration * 1000,
                    "severity": normalized.get("blocking_severity"),
                    "task": normalized.get("blocking_task"),
                    "span_id": span.get("span_id_hex", ""),
                }
            )
        return sorted(blocks, key=lambda block: block["timestamp_ms"])

    def get_job_dispatch(self) -> dict[str, float]:
        """How long LiveKit took to hand the job to this agent, in ms per stage."""
        for span in self.spans:
            stages = {
                key.removeprefix("job_").removesuffix("_latency_seconds"): value * 1000
                for key, value in span.get("_normalized", {}).items()
                if key.startswith("job_")
                and key.endswith("_latency_seconds")
                and value is not None
            }
            if stages:
                return stages
        return {}

    def to_dict(self) -> dict:
        series = self.get_ttfb_series()
        user_bot_latency = self.get_user_bot_latency_series()
        return {
            "series": {s: series[s].to_dict() for s in series},
            "services": list(series.keys()),
            "user_bot_latency": user_bot_latency.to_dict() if user_bot_latency else None,
            "turn_breakdown": self._livekit_turn_breakdown(),
            "turn_counts": self.livekit_turn_counts(),
            "event_loop_blocks": self.get_event_loop_blocks(),
            "job_dispatch": self.get_job_dispatch(),
            "usage": self.usage,
        }
