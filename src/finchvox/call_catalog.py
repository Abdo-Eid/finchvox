"""Call and replay identities shared by storage layouts."""

from dataclasses import dataclass


class CallMatchConflict(ValueError):
    """The supplied identity disagrees with previously recorded evidence."""


@dataclass(frozen=True)
class TraceKey:
    deployment_key: str
    trace_id: str


@dataclass(frozen=True)
class TraceLink:
    call_id: str
    session_id: str
    job_id: str | None
