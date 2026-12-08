import shutil
import subprocess
import tempfile
import time
import wave
from pathlib import Path

from loguru import logger

from finchvox.audio_utils import combine_chunks, find_chunks, find_finalized_audio
from finchvox.collector.config import (
    get_session_audio_dir,
    get_session_dir,
    get_sessions_base_dir,
)
from finchvox.session_lock import session_write_lock


def ffmpeg_available() -> bool:
    try:
        subprocess.run(
            ["ffmpeg", "-version"],
            capture_output=True,
            check=True,
        )
        return True
    except (subprocess.CalledProcessError, FileNotFoundError):
        return False


_FFMPEG_AVAILABLE: bool | None = None


def check_ffmpeg_available() -> bool:
    global _FFMPEG_AVAILABLE
    if _FFMPEG_AVAILABLE is None:
        _FFMPEG_AVAILABLE = ffmpeg_available()
        if _FFMPEG_AVAILABLE:
            logger.info("ffmpeg detected - audio compression enabled")
        else:
            logger.warning("ffmpeg not found - audio will not be compressed")
    return _FFMPEG_AVAILABLE


def compress_to_opus(input_wav: Path, output_opus: Path, previous: Path | None = None) -> bool:
    """Compress to Opus, creating output_opus only once it is complete.

    Playback and the scheduler both treat audio.opus as a finished recording, so
    ffmpeg writes under another name and the file is renamed when it succeeds. If the
    server dies midway, the leftover is overwritten by the next attempt. The dot
    prefix marks it as work in progress, which session downloads leave out.
    """
    partial_opus = output_opus.with_name(f".{output_opus.stem}.partial.opus")
    inputs = ["-i", str(input_wav)]
    if previous is not None:
        inputs = [
            "-i", str(previous), *inputs,
            "-filter_complex", "[0:a][1:a]concat=n=2:v=0:a=1",
        ]
    try:
        subprocess.run(
            [
                "ffmpeg",
                "-y",
                *inputs,
                "-c:a",
                "libopus",
                "-b:a",
                "32k",
                "-application",
                "voip",
                str(partial_opus),
            ],
            check=True,
            capture_output=True,
        )
        partial_opus.replace(output_opus)
        logger.info(f"Compressed audio to {output_opus.name}")
        return True
    except subprocess.CalledProcessError as e:
        logger.error(f"ffmpeg compression failed: {e.stderr.decode()}")
        return False
    finally:
        partial_opus.unlink(missing_ok=True)


class AudioCompressor:
    def __init__(self, data_dir: Path):
        self.data_dir = data_dir

    def compress(self, session_id: str) -> bool:
        session_dir = get_session_dir(self.data_dir, session_id)
        audio_dir = get_session_audio_dir(self.data_dir, session_id)

        sessions_dir = get_sessions_base_dir(self.data_dir)
        output_opus = session_dir / "audio.opus"
        lock = session_write_lock(session_dir)
        with lock:
            chunks = find_chunks(sessions_dir, session_id)
            if not chunks:
                shutil.rmtree(audio_dir, ignore_errors=True)
                return True
            previous = find_finalized_audio(session_dir)
            if previous is not None and (
                previous != output_opus or (session_dir / "livekit_report.json").exists()
            ):
                return False
            snapshot = self._snapshot(session_dir, chunks, previous)
            if snapshot is None:
                return False

        if not check_ffmpeg_available():
            logger.debug(
                f"ffmpeg not available, keeping chunks for {session_id[:8]}..."
            )
            return False

        logger.info(
            f"Compressing audio for session {session_id[:8]}... ({len(chunks)} chunks)"
        )

        with tempfile.TemporaryDirectory(dir=sessions_dir, prefix=".compress-") as staging:
            merged_wav = Path(staging) / "merged.wav"
            staged_opus = Path(staging) / "audio.opus"
            try:
                combine_chunks(chunks, merged_wav, require_matching_format=True)
            except (OSError, wave.Error, EOFError):
                logger.exception("Could not merge audio chunks")
                return False
            if not compress_to_opus(merged_wav, staged_opus, previous):
                return False
            with lock:
                current_chunks = find_chunks(sessions_dir, session_id)
                current_audio = find_finalized_audio(session_dir)
                if snapshot != self._snapshot(session_dir, current_chunks, current_audio):
                    logger.info(f"Audio changed during compression for {session_id[:8]}; retrying later")
                    return False
                if not self._publish(staged_opus, audio_dir, output_opus):
                    return False
                (session_dir / ".audio.partial.opus").unlink(missing_ok=True)
        logger.info(f"Audio compressed for session {session_id[:8]}...")
        return True

    @staticmethod
    def _snapshot(session_dir: Path, chunks: list[tuple[int, Path]], previous: Path | None):
        paths = [path for _, path in chunks]
        if previous is not None:
            paths.append(previous)
        try:
            files = []
            for path in paths:
                stat = path.stat()
                files.append((path, stat.st_ino, stat.st_mtime_ns, stat.st_size))
            return session_dir.stat().st_ino, files
        except FileNotFoundError:
            return None

    @staticmethod
    def _publish(staged_opus: Path, audio_dir: Path, output_opus: Path) -> bool:
        backup = Path(tempfile.mkdtemp(dir=audio_dir.parent, prefix=".chunk-backup-"))
        chunks = backup / "audio"
        try:
            audio_dir.replace(chunks)
            staged_opus.replace(output_opus)
        except OSError:
            if chunks.exists():
                try:
                    chunks.replace(audio_dir)
                except OSError:
                    logger.exception(f"Could not restore audio chunks; backup kept at {backup}")
                    return False
            logger.exception(f"Could not publish compressed audio for {output_opus.parent.name}")
            return False
        finally:
            if not chunks.exists():
                shutil.rmtree(backup, ignore_errors=True)
        shutil.rmtree(backup, ignore_errors=True)
        return True


def _session_needs_compression(
    session_dir: Path, min_inactive_threshold: float, max_inactive_threshold: float
) -> bool:
    chunks = list((session_dir / "audio").glob("chunk_*.wav"))
    if not chunks:
        return False
    latest_chunk_mtime = max(chunk.stat().st_mtime for chunk in chunks)
    return max_inactive_threshold < latest_chunk_mtime < min_inactive_threshold


def find_sessions_to_compress(
    sessions_dir: Path, min_inactive_minutes: int = 1, max_inactive_minutes: int = 60
) -> list[str]:
    if not sessions_dir.exists():
        return []

    now = time.time()
    min_inactive_threshold = now - (min_inactive_minutes * 60)
    max_inactive_threshold = now - (max_inactive_minutes * 60)
    return [
        session_dir.name
        for session_dir in sessions_dir.iterdir()
        if not session_dir.name.startswith(".") and session_dir.is_dir()
        and _session_needs_compression(
            session_dir, min_inactive_threshold, max_inactive_threshold
        )
    ]


def compress_pending_sessions(
    data_dir: Path, min_inactive_minutes: int = 1, max_inactive_minutes: int = 60
) -> int:
    logger.debug("Running scheduled audio compression check")
    sessions = find_sessions_to_compress(
        get_sessions_base_dir(data_dir), min_inactive_minutes, max_inactive_minutes
    )
    if not sessions:
        logger.debug("No sessions require compression")
        return 0

    logger.info(f"Found {len(sessions)} session(s) to compress")
    compressor = AudioCompressor(data_dir)
    return sum(compressor.compress(session_id) for session_id in sessions)
