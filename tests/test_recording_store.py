"""One contract suite for RecordingStore, run against local disk and S3.

S3 runs through moto's ThreadedMotoServer over real HTTP, with path-style
addressing (see the shared fixtures in conftest). Set
``FVOX_TEST_S3_ENDPOINT`` plus the ``FVOX_TEST_S3_*`` variables to run the same
cases against a real S3-compatible provider; moto proves protocol integration,
not production S3.
"""

import asyncio
import json
import subprocess
import sys
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Thread
from uuid import uuid4

import pytest

from finchvox.recording_store import (
    BINDING_FILE,
    OWNER_KEY,
    RecordingStore,
    RecordingStoreMismatch,
    bind_recording_store,
)

PAYLOAD = bytes(range(256)) * 8


@pytest.fixture
def store(store_factory):
    return store_factory()


def _staged(tmp_path: Path, contents: bytes = PAYLOAD) -> Path:
    staged = tmp_path / f"staged-{uuid4().hex}"
    staged.write_bytes(contents)
    return staged


def test_put_head_and_read_back(store, tmp_path):
    store.put("trace/audio.bin", _staged(tmp_path))

    meta = store.head("trace/audio.bin")
    assert meta["size"] == len(PAYLOAD)
    assert store.size("trace/audio.bin") == len(PAYLOAD)
    assert store.read_bytes("trace/audio.bin") == PAYLOAD


def test_s3_put_with_a_lost_response_is_not_retried(tmp_path):
    requests = []

    class S3Handler(BaseHTTPRequestHandler):
        def do_PUT(self):
            requests.append(self.rfile.read(int(self.headers["Content-Length"])))
            if len(requests) == 1:
                self.close_connection = True
                return  # The provider has the bytes, but drops the response.
            self.send_response(200)
            self.send_header("ETag", '"synthetic"')
            self.send_header("Content-Length", "0")
            self.end_headers()

    with ThreadingHTTPServer(("127.0.0.1", 0), S3Handler) as server:
        worker = Thread(target=server.serve_forever)
        worker.start()
        try:
            store = RecordingStore.s3(
                bucket="scratch", prefix="recordings", endpoint=f"http://127.0.0.1:{server.server_port}",
                access_key_id="test", secret_access_key="test", allow_http=True,
            )
            with pytest.raises(OSError, match="Could not write recording"):
                store.put("trace/audio.bin", _staged(tmp_path))
            assert requests == [PAYLOAD]
        finally:
            server.shutdown()
            worker.join()


def test_range_get_uses_an_exclusive_end(store, tmp_path):
    store.put("trace/audio.bin", _staged(tmp_path))

    result = store.get("trace/audio.bin", (10, 20))
    assert result.range == (10, 20)
    assert bytes(result.bytes()) == PAYLOAD[10:20]


def test_streaming_delivers_multiple_chunks(store, tmp_path):
    payload = PAYLOAD * 1024
    store.put("trace/audio.bin", _staged(tmp_path, payload))

    chunks = list(store.stream("trace/audio.bin"))
    assert len(chunks) > 1
    assert b"".join(chunks) == payload
    assert all(len(chunk) >= store.stream_min_chunk_bytes for chunk in chunks[:-1])


def test_async_range_stream_matches_the_slice(store, tmp_path):
    store.put("trace/audio.bin", _staged(tmp_path))

    async def collect():
        result = await store.get_async("trace/audio.bin", (5, 100))
        return b"".join([chunk async for chunk in result.stream(min_chunk_size=64)])

    assert asyncio.run(collect()) == PAYLOAD[5:100]


def test_download_writes_the_whole_object(store, tmp_path):
    store.put("trace/audio.bin", _staged(tmp_path))
    destination = tmp_path / "downloaded.bin"

    store.download("trace/audio.bin", destination)

    assert destination.read_bytes() == PAYLOAD


def test_missing_object_raises_file_not_found(store):
    with pytest.raises(FileNotFoundError):
        store.head("trace/missing.bin")


def test_delete_removes_the_object(store, tmp_path):
    store.put("trace/audio.bin", _staged(tmp_path))

    store.delete("trace/audio.bin")

    with pytest.raises(FileNotFoundError):
        store.head("trace/audio.bin")


def test_delete_prefix_removes_only_that_trace(store, tmp_path):
    store.put("trace-a/audio.bin", _staged(tmp_path))
    store.put("trace-b/audio.bin", _staged(tmp_path))

    store.delete_prefix("trace-a/")

    assert [meta["path"] for meta in store.list("trace-a/")] == []
    assert [meta["path"] for meta in store.list("trace-b/")] == ["trace-b/audio.bin"]


def test_list_reports_stored_objects(store, tmp_path):
    store.put("trace/one.bin", _staged(tmp_path))
    store.put("trace/two.bin", _staged(tmp_path))

    paths = {meta["path"] for meta in store.list("trace/")}

    assert paths == {"trace/one.bin", "trace/two.bin"}


def test_owner_marker_is_claimed_once(store):
    store.ensure_owner("owner-1")
    store.ensure_owner("owner-1")

    with pytest.raises(RecordingStoreMismatch):
        store.ensure_owner("owner-2")


def test_owner_marker_can_be_required(store):
    with pytest.raises(RecordingStoreMismatch):
        store.ensure_owner("owner-1", claim=False)

    store.ensure_owner("owner-1")
    store.ensure_owner("owner-1", claim=False)


def test_binding_reopens_the_same_store(tmp_path, store_factory):
    first = bind_recording_store(tmp_path / "data", store_factory())

    second = bind_recording_store(tmp_path / "data", store_factory())

    binding = json.loads((tmp_path / "data" / BINDING_FILE).read_text(encoding="utf-8"))
    assert binding["version"] == 1
    assert binding["store_id"] == first.store_id == second.store_id


def test_a_second_data_directory_cannot_claim_the_store(tmp_path, store_factory):
    bind_recording_store(tmp_path / "first", store_factory())

    with pytest.raises(RecordingStoreMismatch):
        bind_recording_store(tmp_path / "second", store_factory())


def test_a_changed_target_is_refused(tmp_path, store_factory):
    bind_recording_store(tmp_path / "data", store_factory("one"))

    with pytest.raises(RecordingStoreMismatch):
        bind_recording_store(tmp_path / "data", store_factory("two"))


def test_a_missing_bound_store_is_refused(tmp_path, store_factory, backend):
    store = store_factory()
    bind_recording_store(tmp_path / "data", store)
    if backend == "local":
        (tmp_path / "recordings" / OWNER_KEY).unlink()
    else:
        store.delete(OWNER_KEY)

    with pytest.raises(RecordingStoreMismatch):
        bind_recording_store(tmp_path / "data", store_factory())


def test_a_filesystem_store_moves_with_the_data_directory(tmp_path):
    data = tmp_path / "data"
    bind_recording_store(data, RecordingStore.local(data / "recordings"))
    moved = tmp_path / "moved"
    data.rename(moved)

    store = bind_recording_store(moved, RecordingStore.local(moved / "recordings"))

    binding = json.loads((moved / BINDING_FILE).read_text(encoding="utf-8"))
    assert binding["store_id"] == store.store_id
    assert binding["target"]["root"] == str((moved / "recordings").resolve())


def test_the_cli_refuses_to_start_with_a_mismatched_target(tmp_path):
    data = tmp_path / "data"
    bind_recording_store(data, RecordingStore.local(data / "recordings"))
    binding = json.loads((data / BINDING_FILE).read_text(encoding="utf-8"))
    binding["target"] = {"kind": "s3", "endpoint": None, "region": "us-east-1",
                         "bucket": "other-bucket", "prefix": None}
    (data / BINDING_FILE).write_text(json.dumps(binding), encoding="utf-8")

    result = subprocess.run(
        [sys.executable, "-m", "finchvox.cli", "start", "--data-dir", str(data)],
        check=False, capture_output=True, text=True, timeout=120,
    )

    assert result.returncode != 0
    assert "bound to a different recording store" in result.stderr
