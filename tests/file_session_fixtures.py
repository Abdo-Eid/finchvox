"""Read directory fixtures for unit tests of the UI and ZIP representation."""

import shutil
import tempfile
from pathlib import Path

from loguru import logger

from finchvox.audio_utils import find_chunks, find_finalized_audio
from finchvox.collector.audio_handler import recording_start
from finchvox.recording_store import recording_from_path
from finchvox.session import MALFORMED_SESSION_ERRORS, SAFE_SESSION_ID, Session
from finchvox.session_repository import DEFAULT_PAGE_SIZE, paginate_sessions
from finchvox.ui_routes import register_ui_routes


class FileSessionFixtures:
    def __init__(self, sessions_base_dir, page_size=DEFAULT_PAGE_SIZE):
        self.sessions_base_dir = sessions_base_dir
        self.page_size = page_size

    def open(self, session_id, *, load_metadata=True):
        session = Session(self.sessions_base_dir / session_id, load_metadata=False)
        if not session.trace_file.exists():
            return None
        return Session(session.session_dir, load_metadata=load_metadata)

    def import_zip(self, upload, max_upload_bytes):
        self.sessions_base_dir.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory() as directory:
            session, error = Session.extract_zip(upload, Path(directory), max_upload_bytes)
            if error:
                return None, error
            destination = self.sessions_base_dir / session.session_id
            if destination.exists():
                shutil.rmtree(destination)
            shutil.copytree(session.session_dir, destination)
            return Session(destination), None

    def read_spans(self, session_id):
        return Session(self.sessions_base_dir / session_id, load_metadata=False).get_spans()

    def read_environment(self, session_id):
        return Session(self.sessions_base_dir / session_id, load_metadata=False).read_environment()

    def finalized_recording(self, session_id):
        finalized = find_finalized_audio(self.sessions_base_dir / session_id)
        return recording_from_path(finalized) if finalized is not None else None

    def trace_recording_start(self, session):
        return recording_start(session.session_dir)

    def audio_chunks(self, session_id):
        if (self.sessions_base_dir / session_id / "audio").exists():
            return find_chunks(self.sessions_base_dir, session_id)
        return None

    def delete(self, session_id):
        if not SAFE_SESSION_ID.fullmatch(session_id):
            raise ValueError("Invalid session ID")
        session_dir = self.sessions_base_dir / session_id
        if session_dir.is_symlink() or session_dir.is_junction():
            raise ValueError("Cannot delete a linked session folder")
        if not (session_dir / f"trace_{session_id}.jsonl").is_file():
            raise FileNotFoundError(session_id)
        with tempfile.TemporaryDirectory(dir=self.sessions_base_dir) as staging:
            session_dir.replace(Path(staging) / session_id)
        return True

    def _load_all_sessions(self):
        sessions = []
        for path in self.sessions_base_dir.glob("*"):
            try:
                if (session := self.open(path.name)) is not None:
                    sessions.append(session.to_dict())
            except MALFORMED_SESSION_ERRORS:
                logger.exception(f"Could not read session fixture {path}")
        return sorted(sessions, key=lambda session: session.get("start_time") or 0, reverse=True)

    def list_paginated(self, page=1):
        return paginate_sessions(self._load_all_sessions(), str(self.sessions_base_dir), page, self.page_size)


def register_file_fixture_routes(app, data_dir, **options):
    register_ui_routes(app, data_dir, repository=FileSessionFixtures(data_dir / "sessions"), **options)
