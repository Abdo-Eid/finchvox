"""The framework-neutral part of sending calls to Finchvox.

Framework modules (``finchvox.pipecat``, ``finchvox.livekit``) only hook into
their framework's lifecycle. Where Finchvox is, which credential to send, and
how traces, logs and call artifacts travel are decided here, once.

Settings come from arguments, then ``FINCHVOX_URL`` and ``FINCHVOX_UPLOAD_TOKEN``.
Every upload goes to the one Finchvox listener under ``/ingest``.
"""

from __future__ import annotations

import logging
import os
import threading
from dataclasses import dataclass

from loguru import logger

DEFAULT_URL = "http://127.0.0.1:3000"


@dataclass(frozen=True)
class Connection:
    url: str
    token: str | None

    @classmethod
    def resolve(cls, url: str | None = None, token: str | None = None) -> Connection:
        url = (url or os.environ.get("FINCHVOX_URL") or DEFAULT_URL).rstrip("/")
        token = token or os.environ.get("FINCHVOX_UPLOAD_TOKEN") or None
        if token is None:
            logger.warning(
                "No Finchvox upload credential: set FINCHVOX_UPLOAD_TOKEN. Finchvox will reject this "
                "process's uploads. Issue one in Finchvox under Settings -> Team."
            )
        return cls(url, token)

    @property
    def headers(self) -> dict[str, str]:
        return {"Authorization": f"Bearer {self.token}"} if self.token else {}

    def call_url(self, trace_id: str, path: str) -> str:
        return f"{self.url}/ingest/v1/calls/{trace_id}/{path}"

    def span_exporter(self, *, timeout: float | None = None):
        from opentelemetry.exporter.otlp.proto.http.trace_exporter import (
            OTLPSpanExporter,
        )

        return OTLPSpanExporter(
            endpoint=f"{self.url}/ingest/otlp/v1/traces", headers=self.headers, timeout=timeout,
        )

    def log_handler(self, service_name: str, *, timeout: float | None = None):
        """A stdlib logging handler and its provider, exporting to Finchvox."""
        from opentelemetry.exporter.otlp.proto.http._log_exporter import OTLPLogExporter
        from opentelemetry.instrumentation.logging.handler import LoggingHandler
        from opentelemetry.sdk._logs import LoggerProvider
        from opentelemetry.sdk._logs.export import BatchLogRecordProcessor
        from opentelemetry.sdk.resources import SERVICE_NAME, Resource

        provider = LoggerProvider(resource=Resource.create({SERVICE_NAME: service_name}))
        exporter = OTLPLogExporter(
            endpoint=f"{self.url}/ingest/otlp/v1/logs", headers=self.headers, timeout=timeout,
        )
        provider.add_log_record_processor(BatchLogRecordProcessor(exporter))
        handler = LoggingHandler(level=logging.NOTSET, logger_provider=provider, log_code_attributes=True)
        # Export failures must not enqueue more records for the same failed exporter.
        handler.addFilter(lambda record: not record.name.startswith("opentelemetry.exporter.otlp."))
        return handler, provider

    def check_in_background(self) -> None:
        """Report at startup whether Finchvox accepts this credential, without blocking."""
        threading.Thread(target=self._check, name="finchvox-check", daemon=True).start()

    def _check(self) -> None:
        import json
        import urllib.error
        import urllib.request

        request = urllib.request.Request(f"{self.url}/ingest/v1/whoami", headers=self.headers)
        try:
            with urllib.request.urlopen(request, timeout=3) as response:
                name = json.load(response).get("deployment")
            logger.info(f"Finchvox at {self.url} accepts calls from deployment {name!r}")
        except urllib.error.HTTPError as error:
            if error.code == 401:
                logger.error(f"Finchvox at {self.url} rejected the upload credential (FINCHVOX_UPLOAD_TOKEN)")
            else:
                logger.warning(f"Finchvox at {self.url} answered HTTP {error.code} to the credential check")
        except (OSError, ValueError) as error:
            logger.warning(f"Could not reach Finchvox at {self.url}: {error}")
