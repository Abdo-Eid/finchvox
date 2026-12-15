"""Call and replay identities shared by storage layouts."""

import hashlib
import json
from dataclasses import dataclass

LOCAL_DEPLOYMENT = "local"


def deployment_storage_id(deployment: str, source_id: str) -> str:
    """Namespace a source identifier wherever the existing storage key is global."""
    if deployment == LOCAL_DEPLOYMENT:
        return source_id
    encoded = json.dumps([deployment, source_id], separators=(",", ":")).encode()
    return "shared-" + hashlib.sha256(encoded).hexdigest()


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

