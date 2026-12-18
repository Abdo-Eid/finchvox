"""One HTTP delivery path for recordings from any object store.

HTTP range parsing stays here, apart from storage and lifecycle code. The route
passes a ``Recording``; this module decides between a full response, a single
byte range, ``416``, and ``HEAD``. Multiple ranges are ignored, which RFC 9110
allows, rather than returning a multipart body.

The storage response is acquired before response headers are sent, so an initial
missing object or backend failure becomes a normal HTTP error instead of a
truncated response.
"""

import re
from dataclasses import dataclass

from fastapi import HTTPException, Request
from fastapi.responses import Response, StreamingResponse
from loguru import logger
from obstore.exceptions import BaseError

from finchvox.recording_store import Recording

FINALIZED_AUDIO_MEDIA_TYPES = {
    ".opus": "audio/opus",
    ".wav": "audio/wav",
    ".mp3": "audio/mpeg",
    ".ogg": "audio/ogg",
    ".flac": "audio/flac",
    ".webm": "audio/webm",
    ".m4a": "audio/mp4",
}

_RANGE_HEADER = re.compile(r"bytes=(\d*)-(\d*)", re.IGNORECASE)


@dataclass(frozen=True)
class ByteRange:
    start: int
    end: int  # inclusive


class UnsatisfiableRange(Exception):
    def __init__(self, size: int):
        self.size = size
        super().__init__(f"No satisfiable byte range in a {size}-byte object")


def parse_range_header(header: str | None, size: int) -> ByteRange | None:
    """Return one inclusive byte range, or ``None`` to send the whole object.

    Malformed headers, unknown units and multiple ranges are ignored, as RFC
    9110 permits. A syntactically valid range outside the object raises
    ``UnsatisfiableRange`` so the caller can send ``416``.
    """
    if not header or len(header) > 256:
        return None
    match = _RANGE_HEADER.fullmatch(header.strip())
    if match is None:
        return None
    first, last = match.groups()
    if not first and not last:
        return None

    if not first:
        suffix = int(last)
        if suffix == 0 or size == 0:
            raise UnsatisfiableRange(size)
        return ByteRange(max(size - suffix, 0), size - 1)

    start = int(first)
    if start >= size:
        raise UnsatisfiableRange(size)
    end = size - 1 if not last else min(int(last), size - 1)
    if end < start:
        return None
    return ByteRange(start, end)


def _if_range_matches(header: str | None, etag: str | None) -> bool:
    """Accept a strong ETag validator only; weak and dated validators fall back.

    Returns True when there is no ``If-Range`` header, so an ordinary range
    request keeps its range.
    """
    if header is None:
        return True
    return etag is not None and header == etag


async def recording_response(
    request: Request,
    recording: Recording,
    *,
    media_type: str,
    disposition: str,
    filename: str,
) -> Response:
    try:
        stat = await recording.stat_async()
    except FileNotFoundError as error:
        raise HTTPException(status_code=404, detail="Recording not found") from error
    except (BaseError, OSError) as error:
        logger.exception("Could not read recording metadata")
        raise HTTPException(status_code=503, detail="Recording storage is unavailable") from error

    etag = recording.etag()
    headers = {
        "Accept-Ranges": "bytes",
        "Content-Disposition": f"{disposition}; filename={filename}",
    }
    if etag is not None:
        headers["ETag"] = etag
    if request.method == "HEAD":
        headers["Content-Length"] = str(stat.size)
        return Response(headers=headers, media_type=media_type)

    range_header = request.headers.get("range")
    if range_header is not None and not _if_range_matches(request.headers.get("if-range"), etag):
        range_header = None

    try:
        byte_range = parse_range_header(range_header, stat.size)
    except UnsatisfiableRange as error:
        return Response(
            status_code=416,
            headers={**headers, "Content-Range": f"bytes */{error.size}"},
            media_type=media_type,
        )

    try:
        if byte_range is None:
            status_code = 200
            length = stat.size
            bounds = (0, length)
        else:
            # obstore ranges are half-open; HTTP ranges are inclusive.
            status_code = 206
            length = byte_range.end - byte_range.start + 1
            bounds = (byte_range.start, byte_range.end + 1)
            headers["Content-Range"] = f"bytes {byte_range.start}-{byte_range.end}/{stat.size}"
        result = await recording.open_async(
            bounds if byte_range is not None else None, if_match=stat.backend_etag,
        )
        if result.meta["size"] != stat.size or result.range != bounds:
            raise OSError("Recording metadata changed before delivery")
    except FileNotFoundError as error:
        raise HTTPException(status_code=404, detail="Recording not found") from error
    except (BaseError, OSError) as error:
        logger.exception("Could not open recording")
        raise HTTPException(status_code=503, detail="Recording storage is unavailable") from error

    headers["Content-Length"] = str(length)
    return StreamingResponse(
        _chunks(result, recording.store.stream_min_chunk_bytes),
        status_code=status_code,
        headers=headers,
        media_type=media_type,
    )


async def _chunks(result, min_chunk_size):
    try:
        async for chunk in result.stream(min_chunk_size=min_chunk_size):
            yield chunk
    except (BaseError, OSError):
        # Headers are already sent, so the only honest signal left is closing the
        # connection. Keep the failure in the server log.
        logger.exception("Recording stream failed after the response started")
        raise


__all__ = ["ByteRange", "UnsatisfiableRange", "parse_range_header", "recording_response"]
