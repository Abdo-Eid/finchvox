"""One HTTP delivery suite for recordings, run against local disk and S3.

The same range, conditional-request, and streaming cases must pass for both
backends because the audio route does not branch on the backend.
"""

import hashlib
from uuid import uuid4

import pytest
from fastapi import FastAPI, Request
from fastapi.testclient import TestClient

from finchvox.recording_response import recording_response
from finchvox.recording_store import Recording

DATA = bytes(range(256)) * 4  # 1024 bytes, every byte value repeats four times
SIZE = len(DATA)


@pytest.fixture
def recording(store_factory, tmp_path):
    store = store_factory()
    staged = tmp_path / f"staged-{uuid4().hex}"
    staged.write_bytes(DATA)
    key = f"trace/{hashlib.sha256(DATA).hexdigest()}.bin"
    store.put(key, staged)
    return Recording(store, key, ".bin")


@pytest.fixture
def client(recording):
    app = FastAPI()

    @app.get("/audio")
    async def audio(request: Request):
        return await recording_response(
            request,
            recording,
            media_type="audio/wav",
            disposition="inline",
            filename="audio.wav",
        )

    @app.head("/audio")
    async def head_audio(request: Request):
        return await recording_response(
            request,
            recording,
            media_type="audio/wav",
            disposition="inline",
            filename="audio.wav",
        )

    return TestClient(app)


def test_full_get_reports_the_representation(client):
    response = client.get("/audio")

    assert response.status_code == 200
    assert response.content == DATA
    assert response.headers["content-length"] == str(SIZE)
    assert response.headers["accept-ranges"] == "bytes"
    assert response.headers["content-type"] == "audio/wav"
    assert response.headers["content-disposition"] == "inline; filename=audio.wav"
    assert response.headers["etag"].startswith('"')


def test_head_sends_metadata_without_a_body(client):
    response = client.head("/audio")

    assert response.status_code == 200
    assert response.content == b""
    assert response.headers["content-length"] == str(SIZE)
    assert response.headers["accept-ranges"] == "bytes"


@pytest.mark.parametrize(
    ("header", "status", "content_range", "body"),
    [
        pytest.param("bytes=0-0", 206, "bytes 0-0/1024", DATA[0:1], id="first-byte"),
        pytest.param("bytes=10-19", 206, "bytes 10-19/1024", DATA[10:20], id="middle"),
        pytest.param("bytes=1023-1023", 206, "bytes 1023-1023/1024", DATA[1023:], id="last-byte"),
        pytest.param("bytes=1000-", 206, "bytes 1000-1023/1024", DATA[1000:], id="open-ended"),
        pytest.param("bytes=-24", 206, "bytes 1000-1023/1024", DATA[1000:], id="suffix"),
        pytest.param("bytes=-5000", 206, "bytes 0-1023/1024", DATA, id="suffix-longer-than-object"),
        pytest.param("bytes=1000-5000", 206, "bytes 1000-1023/1024", DATA[1000:], id="end-clamped"),
        pytest.param("bytes=0-1,5-6", 200, None, DATA, id="multiple-ranges-ignored"),
        pytest.param("bytes=abc", 200, None, DATA, id="malformed-ignored"),
        pytest.param("items=0-1", 200, None, DATA, id="unknown-unit-ignored"),
        pytest.param("bytes=1024-", 416, "bytes */1024", b"", id="start-past-end"),
        pytest.param("bytes=-0", 416, "bytes */1024", b"", id="empty-suffix"),
    ],
)
def test_single_range_delivery(client, header, status, content_range, body):
    response = client.get("/audio", headers={"Range": header})

    assert response.status_code == status
    assert response.content == body
    if content_range is not None:
        assert response.headers["content-range"] == content_range
    else:
        assert "content-range" not in response.headers
    if status == 206:
        assert response.headers["content-length"] == str(len(body))


def test_if_range_with_the_current_etag_keeps_the_range(client):
    etag = client.get("/audio").headers["etag"]

    response = client.get("/audio", headers={"Range": "bytes=0-9", "If-Range": etag})

    assert response.status_code == 206
    assert response.content == DATA[:10]
    assert response.headers["content-range"] == "bytes 0-9/1024"


@pytest.mark.parametrize("validator", [pytest.param("stale", id="different"), pytest.param(None, id="weak")])
def test_if_range_without_a_matching_strong_etag_sends_the_full_body(client, validator):
    etag = client.get("/audio").headers["etag"]
    if validator is None:
        validator = f"W/{etag}"

    response = client.get("/audio", headers={"Range": "bytes=0-9", "If-Range": validator})

    assert response.status_code == 200
    assert response.content == DATA


def test_missing_recording_is_a_404(recording):
    app = FastAPI()

    @app.get("/audio")
    async def audio(request: Request):
        missing = Recording(recording.store, "trace/missing.bin", ".bin")
        return await recording_response(
            request, missing, media_type="audio/wav", disposition="inline", filename="audio.wav"
        )

    response = TestClient(app).get("/audio")

    assert response.status_code == 404


@pytest.fixture
def empty_recording(store_factory, tmp_path):
    store = store_factory("empty")
    staged = tmp_path / f"empty-{uuid4().hex}"
    staged.write_bytes(b"")
    store.put("trace/empty.bin", staged)
    return Recording(store, "trace/empty.bin", ".bin")


def test_empty_object_serves_an_empty_full_response(store_factory, empty_recording):
    app = FastAPI()

    @app.get("/audio")
    async def audio(request: Request):
        return await recording_response(
            request, empty_recording, media_type="audio/wav", disposition="inline", filename="audio.wav"
        )

    client = TestClient(app)
    response = client.get("/audio")
    ranged = client.get("/audio", headers={"Range": "bytes=0-0"})

    assert response.status_code == 200
    assert response.content == b""
    assert response.headers["content-length"] == "0"
    assert ranged.status_code == 416
    assert ranged.headers["content-range"] == "bytes */0"
