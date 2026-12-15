"""Send Pipecat calls to Finchvox.

    import finchvox.pipecat

    finchvox.pipecat.init(service_name="my-bot")  # FINCHVOX_URL, FINCHVOX_UPLOAD_TOKEN
    pipeline = Pipeline([..., transport.output(), finchvox.pipecat.FinchvoxProcessor()])

Traces and logs go to Finchvox's OTLP/HTTP endpoint. ``FinchvoxProcessor``
uploads the conversation audio in numbered parts during the call.
"""

from __future__ import annotations

import logging
from importlib.metadata import version
from pathlib import Path

from loguru import logger
from opentelemetry import trace as otel_trace
from opentelemetry.sdk.trace import TracerProvider

from finchvox.client import Connection
from finchvox.environment import EnvironmentSpanProcessor, capture_environment
from finchvox.processor import FinchvoxProcessor

_connection: Connection | None = None
_allowed_log_modules: set[str] = {"pipecat.", "finchvox.", "__main__"}
_app_root: Path | None = None


def connection() -> Connection | None:
    """The connection ``init()`` set up, or None before it is called."""
    return _connection


def init(
    service_name: str = "pipecat-app",
    *,
    url: str | None = None,
    token: str | None = None,
    capture_logs: bool = True,
    log_modules: list[str] | None = None,
    app_root: str | Path | None = None,
) -> None:
    """Send this Pipecat application's traces, logs and audio to Finchvox.

    Call it before the pipeline starts, and run the pipeline with
    ``enable_tracing=True``.

    Args:
        service_name: Name identifying this application in traces.
        url: Finchvox origin. Defaults to ``FINCHVOX_URL``, then http://127.0.0.1:3000.
        token: Upload credential. Defaults to ``FINCHVOX_UPLOAD_TOKEN``.
        capture_logs: Bridge application logs into OpenTelemetry traces.
        log_modules: Additional module prefixes whose logs should be captured
            (e.g. ``["myapp."]``). Pipecat and finchvox logs are always captured.
        app_root: Root directory of the application source. Logs from files
            under this path are captured automatically. Defaults to ``cwd()``.
    """
    global _connection, _app_root

    if _connection is not None:
        logger.warning("finchvox.pipecat.init() already called, skipping")
        return

    _app_root = Path(app_root).resolve() if app_root is not None else Path.cwd()
    for module in log_modules or ():
        _allowed_log_modules.add(module if module.endswith(".") else f"{module}.")

    from pipecat.utils.tracing.setup import setup_tracing

    target = Connection.resolve(url, token)
    setup_tracing(service_name=service_name, exporter=target.span_exporter())

    capture_environment()
    provider = otel_trace.get_tracer_provider()
    if isinstance(provider, TracerProvider):
        provider.add_span_processor(EnvironmentSpanProcessor(target))

    if capture_logs:
        _setup_log_capture(service_name, target)

    _connection = target
    target.check_in_background()
    logger.info(
        f"Finchvox v{version('finchvox')} initialized with service_name='{service_name}', "
        f"url='{target.url}', capture_logs={capture_logs}"
    )


def _is_allowed_source(module: str, pathname: str | None) -> bool:
    """Check if a log source should be captured.

    A source is allowed if:
    1. The module name matches an allowed prefix (pipecat., finchvox., __main__), OR
    2. The file path is within the app_root directory (excluding site-packages, .venv)
    """
    for prefix in _allowed_log_modules:
        if prefix == "__main__":
            if module == "__main__":
                return True
        elif module.startswith(prefix):
            return True

    if pathname and _app_root:
        try:
            path = Path(pathname).resolve()
            if path.is_relative_to(_app_root):
                path_str = str(path)
                if "site-packages" not in path_str and "/.venv/" not in path_str:
                    return True
        except (ValueError, OSError):
            pass

    return False


class TraceContextLoggingHandler(logging.Handler):
    """LoggingHandler that only emits logs with active Pipecat trace context.

    This handler wraps OpenTelemetry's LoggingHandler and only forwards logs
    when there is a valid active OpenTelemetry span from the pipeline.

    The key difference from using a Filter is that this handler keeps the
    trace context attached during the entire emit() call, including when
    LoggingHandler._translate() calls get_current() to read the trace context.

    Logs without trace context are silently dropped here but still appear
    in the console via other handlers (loguru's default sink).
    """

    def __init__(self, otel_handler: logging.Handler):
        super().__init__()
        self._otel_handler = otel_handler

    def emit(self, record: logging.LogRecord) -> None:
        module = record.name or ""
        pathname = getattr(record, "pathname", None)
        if not _is_allowed_source(module, pathname):
            return

        ctx = _get_pipecat_context()
        if ctx:
            from opentelemetry.context import attach, detach

            token = attach(ctx)
            try:
                self._otel_handler.emit(record)
            finally:
                detach(token)


def _setup_log_capture(service_name: str, target: Connection) -> None:
    """Set up OpenTelemetry log capture and export."""
    from opentelemetry.instrumentation.logging import LoggingInstrumentor

    otel_handler, _ = target.log_handler(service_name)
    logging.getLogger().addHandler(TraceContextLoggingHandler(otel_handler))
    logging.getLogger().setLevel(logging.DEBUG)

    LoggingInstrumentor().instrument(set_logging_format=True, enable_log_auto_instrumentation=False)
    _setup_loguru_bridge()
    logger.debug("OpenTelemetry log capture initialized")


def _get_pipecat_context():
    """Return active OpenTelemetry context without a global pipeline singleton."""
    if otel_trace.get_current_span().get_span_context().is_valid:
        from opentelemetry.context import get_current

        return get_current()

    return None


def _setup_loguru_bridge() -> None:
    """Bridge loguru logs to stdlib logging so they get captured by OTel.

    Uses logger.configure(patcher=...) instead of logger.add(sink) because
    patchers survive logger.remove() calls. This is important because Pipecat's
    runner calls logger.remove() to reconfigure logging.

    This bridge preserves active OpenTelemetry context while forwarding logs,
    ensuring logs during active turns are associated with the correct trace.
    """
    from loguru import logger as loguru_logger

    def log_patcher(record):
        level_name = record["level"].name
        stdlib_level = getattr(logging, level_name.upper(), logging.INFO)
        module_name = record["name"] or "loguru"
        pathname = record["file"].path if record.get("file") else None
        lineno = record.get("line", 0)
        func_name = record.get("function", "")

        stdlib_logger = logging.getLogger(module_name)
        log_record = stdlib_logger.makeRecord(
            name=module_name,
            level=stdlib_level,
            fn=pathname or "",
            lno=lineno,
            msg=record["message"],
            args=(),
            exc_info=None,
            func=func_name,
        )

        turn_context = _get_pipecat_context()

        if turn_context:
            from opentelemetry.context import attach, detach

            token = attach(turn_context)
            try:
                stdlib_logger.handle(log_record)
            finally:
                detach(token)
        else:
            stdlib_logger.handle(log_record)

    loguru_logger.configure(patcher=log_patcher)


__all__ = ["FinchvoxProcessor", "connection", "init"]
