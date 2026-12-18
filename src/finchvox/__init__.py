"""Finchvox: open-source observability for LiveKit voice agents.

Send calls from your framework with its module:

- ``finchvox.livekit``: LiveKit Agents (or set ``LIVEKIT_OBSERVABILITY_URL``)
- ``finchvox.pipecat``: Pipecat

Any other framework that exports OpenTelemetry can send traces and logs to
``<finchvox>/ingest/otlp`` with an upload credential, without Finchvox code.
"""
