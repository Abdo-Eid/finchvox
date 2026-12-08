"""Persist OpenTelemetry spans and logs as session JSONL records."""

import json
from collections.abc import Callable
from pathlib import Path

from google.protobuf.json_format import MessageToDict, SerializeToJsonError
from loguru import logger

from finchvox.collector.config import get_session_dir
from finchvox.session_lock import session_write_lock


def _record_dict(record, resource, scope) -> dict:
    data = MessageToDict(record, preserving_proto_field_name=True)
    # Protobuf JSON uses base64 for IDs; the archive also keeps the hex form.
    data["trace_id_hex"] = record.trace_id.hex()
    if record.span_id:
        data["span_id_hex"] = record.span_id.hex()
    if resource:
        data["resource"] = MessageToDict(resource, preserving_proto_field_name=True)
    if scope:
        data["instrumentation_scope"] = MessageToDict(scope, preserving_proto_field_name=True)
    return data


def _append_record(path: Path, record: dict) -> bool:
    session_dir = path.parent
    with session_write_lock(session_dir):
        session_dir.mkdir(parents=True, exist_ok=True)
        first_record = not path.exists()
        with path.open("a") as file:
            json.dump(record, file)
            file.write("\n")
    return first_record


class SpanWriter:
    """Handles writing spans to JSONL files organized by trace_id."""

    def __init__(self, data_dir: Path, *, on_write: Callable[[str], None] | None = None):
        """
        Initialize SpanWriter.

        Args:
            data_dir: Base data directory (e.g., ~/.finchvox)
        """
        self.data_dir = data_dir
        self.on_write = on_write

    def write_span(self, span, resource_spans, scope_spans) -> bool:
        """Append a span and report whether the write completed."""
        try:
            # Extract trace_id as hex string
            trace_id_hex = span.trace_id.hex()

            session_dir = get_session_dir(self.data_dir, trace_id_hex)
            span_dict = _record_dict(span, resource_spans.resource, scope_spans.scope)
            span_dict.setdefault("span_id_hex", "")
            if span.parent_span_id:
                span_dict["parent_span_id_hex"] = span.parent_span_id.hex()
            trace_file = session_dir / f"trace_{trace_id_hex}.jsonl"
            if _append_record(trace_file, span_dict):
                logger.info(f"New session {trace_id_hex} - first span type: {span.name or 'UNKNOWN'}")

            logger.debug(f"Wrote span {span.span_id.hex()} to {trace_file}")
        except (OSError, SerializeToJsonError, TypeError, ValueError) as e:
            # One unwritable span must not drop the rest of its export batch.
            logger.exception(f"Failed to write span: {e}")
            return False
        if self.on_write is not None:
            self.on_write(trace_id_hex)
        return True


class LogWriter:
    """Write logs that have a trace ID to their session."""

    def __init__(self, data_dir: Path):
        self.data_dir = data_dir

    def write_log(self, log_record, resource_logs, scope_logs) -> bool:
        trace_id = log_record.trace_id
        if trace_id in (b"", b"\x00" * 16):
            return False
        try:
            trace_id_hex = trace_id.hex()
            session_dir = get_session_dir(self.data_dir, trace_id_hex)
            log_file = session_dir / f"logs_{trace_id_hex}.jsonl"
            _append_record(log_file, self.convert_log(log_record, resource_logs, scope_logs))
            logger.debug(f"Wrote log to {log_file}")
            return True
        except (OSError, SerializeToJsonError, TypeError, ValueError) as e:
            # One unwritable log must not drop the rest of its export batch.
            logger.exception(f"Failed to write log: {e}")
            return False

    @staticmethod
    def convert_log(log_record, resource_logs, scope_logs) -> dict:
        return _record_dict(log_record, resource_logs.resource, scope_logs.scope)
