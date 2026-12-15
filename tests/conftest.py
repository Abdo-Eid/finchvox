import logging
import os
import struct
import tempfile
import wave
from pathlib import Path
from uuid import uuid4

import boto3
import pytest
from moto.server import ThreadedMotoServer

from finchvox.recording_store import RecordingStore


def _create_wav_file(
    path: Path, duration_seconds: float = 1.0, sample_rate: int = 16000
):
    num_samples = int(duration_seconds * sample_rate)
    with wave.open(str(path), "wb") as wf:
        wf.setnchannels(2)
        wf.setsampwidth(2)
        wf.setframerate(sample_rate)
        samples = [0] * (num_samples * 2)
        wf.writeframes(struct.pack(f"{len(samples)}h", *samples))


@pytest.fixture(autouse=True)
def listener_ports_are_free(monkeypatch):
    """`finchvox start` checks its port before printing the banner. In-process tests
    run it with a stand-in server, so the real port on this machine must not matter.
    Tests of the check itself undo this with monkeypatch.undo() or their own patch."""
    import finchvox.cli

    monkeypatch.setattr(finchvox.cli, "_port_is_free", lambda host, port: True)


@pytest.fixture
def create_wav_file():
    return _create_wav_file


@pytest.fixture
def temp_sessions_dir():
    with tempfile.TemporaryDirectory() as tmpdir:
        yield Path(tmpdir)


@pytest.fixture
def temp_data_dir():
    with tempfile.TemporaryDirectory() as tmpdir:
        data_dir = Path(tmpdir)
        sessions_dir = data_dir / "sessions"
        sessions_dir.mkdir()
        yield data_dir


@pytest.fixture(scope="session")
def moto_endpoint():
    """HTTP S3 endpoint: moto by default, or FVOX_TEST_S3_ENDPOINT for a real provider."""
    endpoint = os.environ.get("FVOX_TEST_S3_ENDPOINT")
    if endpoint:
        yield endpoint
        return
    logging.getLogger("werkzeug").setLevel(logging.ERROR)
    server = ThreadedMotoServer(ip_address="127.0.0.1", port=0, verbose=False)
    server.start()
    host, port = server.get_host_and_port()
    try:
        yield f"http://{host}:{port}"
    finally:
        server.stop()


@pytest.fixture(scope="session")
def s3_environment(moto_endpoint):
    """Credentials, region and bucket for the active S3 endpoint.

    With ``FVOX_TEST_S3_ENDPOINT`` the suite runs against a real provider:
    supply ``FVOX_TEST_S3_BUCKET``, ``FVOX_TEST_S3_ACCESS_KEY``,
    ``FVOX_TEST_S3_SECRET_KEY`` and optionally ``FVOX_TEST_S3_REGION``. With
    moto the fixtures create a throwaway bucket and use moto's test keys.
    """
    endpoint = moto_endpoint
    real = os.environ.get("FVOX_TEST_S3_ENDPOINT")
    if not real:
        return {
            "endpoint": endpoint,
            "bucket": None,
            "region": "us-east-1",
            "access_key_id": "test",
            "secret_access_key": "test",
            "allow_http": True,
        }
    bucket = os.environ.get("FVOX_TEST_S3_BUCKET")
    access = os.environ.get("FVOX_TEST_S3_ACCESS_KEY")
    secret = os.environ.get("FVOX_TEST_S3_SECRET_KEY")
    missing = [
        name for name, value in (
            ("FVOX_TEST_S3_BUCKET", bucket),
            ("FVOX_TEST_S3_ACCESS_KEY", access),
            ("FVOX_TEST_S3_SECRET_KEY", secret),
        ) if not value
    ]
    if missing:
        pytest.exit(f"FVOX_TEST_S3_ENDPOINT requires {', '.join(missing)}")
    return {
        "endpoint": endpoint,
        "bucket": bucket,
        "region": os.environ.get("FVOX_TEST_S3_REGION", "us-east-1"),
        "access_key_id": access,
        "secret_access_key": secret,
        "allow_http": endpoint.startswith("http://"),
    }


@pytest.fixture
def s3_bucket(moto_endpoint, s3_environment):
    """A throwaway bucket on moto, or the configured real bucket."""
    bucket = s3_environment["bucket"] or f"recordings-{uuid4().hex}"
    client = boto3.client(
        "s3",
        endpoint_url=moto_endpoint,
        aws_access_key_id=s3_environment["access_key_id"],
        aws_secret_access_key=s3_environment["secret_access_key"],
        region_name=s3_environment["region"],
    )
    if not s3_environment["bucket"]:
        client.create_bucket(Bucket=bucket)
    else:
        assert not client.get_bucket_versioning(Bucket=bucket).get("Status"), "Use a never-versioned scratch bucket"
    try:
        yield bucket
    finally:
        if not s3_environment["bucket"]:
            for page in client.get_paginator("list_objects_v2").paginate(Bucket=bucket):
                for item in page.get("Contents", []):
                    client.delete_object(Bucket=bucket, Key=item["Key"])
            client.delete_bucket(Bucket=bucket)


@pytest.fixture(params=["local", "s3"])
def backend(request):
    return request.param


@pytest.fixture
def store_factory(tmp_path, backend, s3_bucket, s3_environment):
    """Build stores of the parametrized backend; ``name`` separates targets."""
    if backend == "local":
        yield lambda name="recordings": RecordingStore.local(tmp_path / name)
        return
    prefix = uuid4().hex
    stores = {}

    def make(name="recordings"):
        if name not in stores:
            stores[name] = RecordingStore.s3(
                **{**s3_environment, "bucket": s3_bucket}, prefix=f"{prefix}-{name}",
            )
        return stores[name]

    try:
        yield make
    finally:
        for store in stores.values():
            store.delete_many([meta["path"] for meta in store.list()])
