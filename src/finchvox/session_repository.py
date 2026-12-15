import math
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, BinaryIO, Protocol

if TYPE_CHECKING:
    from finchvox.recording_store import Recording
    from finchvox.session import Session

DEFAULT_PAGE_SIZE = 50


@dataclass
class PaginatedSessions:
    sessions: list[dict]
    total_count: int
    total_pages: int
    page: int
    page_size: int
    has_previous_page: bool
    has_next_page: bool
    data_dir: str
    # Counted over every session, not only this page: the sessions page shows
    # them in its stat strip.
    totals: dict[str, int]

    def to_dict(self) -> dict:
        return {
            "sessions": self.sessions,
            "total_count": self.total_count,
            "total_pages": self.total_pages,
            "page": self.page,
            "page_size": self.page_size,
            "has_previous_page": self.has_previous_page,
            "has_next_page": self.has_next_page,
            "data_dir": self.data_dir,
            "totals": self.totals,
        }


class ReplayRepository(Protocol):
    """Operations the replay routes need from the selected store."""

    def open(self, session_id: str, *, load_metadata: bool = True) -> "Session | None": ...
    def list_paginated(self, page: int = 1) -> PaginatedSessions: ...
    def read_spans(self, session_id: str) -> list[dict]: ...
    def recording_match_evidence(self, session_id: str) -> tuple[list[dict], str]: ...
    def read_environment(self, session_id: str) -> object: ...
    def trace_recording_start(self, session: "Session") -> int | None: ...
    def finalized_recording(self, session_id: str) -> "Recording | None": ...
    def audio_chunks(self, session_id: str) -> list[tuple[int, Path]] | None: ...
    def import_zip(self, upload: BinaryIO, max_upload_bytes: int) -> "tuple[Session | None, str | None]": ...
    def delete(self, session_id: str) -> bool: ...


def paginate_sessions(
    sessions: list[dict], data_dir: str, page: int, page_size: int = DEFAULT_PAGE_SIZE,
) -> PaginatedSessions:
    total_count = len(sessions)
    total_pages = max(1, math.ceil(total_count / page_size))
    page = max(1, min(page, total_pages))
    start_index = (page - 1) * page_size
    return PaginatedSessions(
        sessions=sessions[start_index:start_index + page_size],
        total_count=total_count,
        total_pages=total_pages,
        page=page,
        page_size=page_size,
        has_previous_page=page > 1,
        has_next_page=page < total_pages,
        data_dir=data_dir,
        totals={
            "sessions": total_count,
            "livekit": sum(1 for session in sessions if session.get("platform") == "livekit"),
            "errors": sum(session.get("error_count") or 0 for session in sessions),
        },
    )
