"""Recording bytes in an object store, independent of the backend.

Published recordings are immutable. A key is ``<namespace>/<sha256><extension>``
and is never reused for different bytes, so a reference in DuckDB and the bytes
in the store can be reconciled without versioning.

The same code runs on a local directory (obstore's ``LocalStore``) and on
S3-compatible storage (``S3Store``). HTTP delivery lives in
``finchvox.recording_response`` and does not branch on the backend.
"""

from __future__ import annotations

import json
import os
import re
import tempfile
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import timedelta
from hashlib import sha256
from pathlib import Path
from uuid import uuid4

import obstore as obs
from obstore.exceptions import AlreadyExistsError, BaseError
from obstore.store import LocalStore, ObjectStore, S3Store

from finchvox.config import (
    RecordingStoreSettings,
    S3Settings,
    verify_s3_endpoint_environment,
)

BINDING_FILE = "recording-store.json"
OWNER_KEY = ".finchvox-store"
GENERATION_KEY = ".finchvox-generation"
_ARTIFACT_DIGEST = re.compile(r"[0-9a-f]{64}")
_OTEL_TRACE_ID = re.compile(r"[0-9a-f]{32}")
_STORE_DEFAULTS = RecordingStoreSettings()
_S3_DEFAULTS = S3Settings()


class RecordingStoreMismatch(RuntimeError):
    """The data directory is bound to a different recording store."""


def recording_namespace(trace_id: str) -> str:
    """Preserve canonical OTLP paths; encode other IDs without filesystem aliases."""
    if _OTEL_TRACE_ID.fullmatch(trace_id):
        return trace_id
    return "archive-" + sha256(trace_id.encode()).hexdigest()


class RecordingStore:
    """Object-store operations Finchvox needs, with no lifecycle rules.

    Publication, deletion and receipts stay in ``DuckDBCapture``. This class only
    moves bytes and validates which store a data directory owns.
    """

    def __init__(
        self,
        backend: ObjectStore,
        identity: dict[str, str | None],
        *,
        local_root: Path | None = None,
        store_id: str | None = None,
        stream_min_chunk_kib: int = _STORE_DEFAULTS.stream_min_chunk_kib,
    ):
        self.backend = backend
        self.identity = identity
        self.local_root = local_root
        self.store_id = store_id
        self.stream_min_chunk_bytes = stream_min_chunk_kib * 1024

    @classmethod
    def local(cls, root: Path, *, stream_min_chunk_kib: int = _STORE_DEFAULTS.stream_min_chunk_kib) -> RecordingStore:
        root = Path(root).expanduser().resolve()
        root.mkdir(parents=True, exist_ok=True)
        return cls(
            LocalStore(root, automatic_cleanup=True, mkdir=True),
            {"kind": "filesystem", "root": str(root)},
            local_root=root,
            stream_min_chunk_kib=stream_min_chunk_kib,
        )

    @classmethod
    def s3(
        cls,
        *,
        bucket: str,
        region: str = _S3_DEFAULTS.region,
        endpoint: str | None = None,
        prefix: str | None = None,
        access_key_id: str | None = None,
        secret_access_key: str | None = None,
        allow_http: bool = _S3_DEFAULTS.allow_http,
        request_timeout_seconds: int = _S3_DEFAULTS.request_timeout_seconds,
        connect_timeout_seconds: int = _S3_DEFAULTS.connect_timeout_seconds,
        stream_min_chunk_kib: int = _STORE_DEFAULTS.stream_min_chunk_kib,
    ) -> RecordingStore:
        prefix = prefix.strip("/") if prefix else None
        if prefix is None or not re.fullmatch(r"[A-Za-z0-9_-]+", prefix):
            raise ValueError("S3 recordings require a single dedicated prefix (letters, digits, _ or -)")
        config: dict[str, object] = {"bucket": bucket, "region": region}
        if endpoint:
            config["endpoint"] = endpoint
        if prefix:
            config["prefix"] = prefix
        if access_key_id:
            config["access_key_id"] = access_key_id
        if secret_access_key:
            config["secret_access_key"] = secret_access_key
        verify_s3_endpoint_environment()
        backend = S3Store(
            **config,
            # The journal must see an ambiguous write. A successful internal
            # retry could hide a request that is still running at the provider.
            retry_config={"max_retries": 0},
            client_options={
                "allow_http": allow_http,
                "timeout": timedelta(seconds=request_timeout_seconds),
                "connect_timeout": timedelta(seconds=connect_timeout_seconds),
            },
        )
        return cls(
            backend,
            {
                "kind": "s3",
                "endpoint": endpoint,
                "region": region,
                "bucket": bucket,
                "prefix": prefix,
            },
            stream_min_chunk_kib=stream_min_chunk_kib,
        )

    def put(self, key: str, staged: Path) -> None:
        try:
            obs.put(self.backend, key, staged)
        except BaseError as error:
            raise OSError("Could not write recording") from error

    async def put_async(self, key: str, staged: Path) -> None:
        await obs.put_async(self.backend, key, staged)

    def head(self, key: str) -> dict:
        return obs.head(self.backend, key)

    async def head_async(self, key: str) -> dict:
        return await obs.head_async(self.backend, key)

    def size(self, key: str) -> int:
        return self.head(key)["size"]

    def get(self, key: str, byte_range: tuple[int, int] | None = None):
        """Return an obstore GetResult for a full object or ``(start, end)`` range.

        The end offset is exclusive, matching obstore and HTTP's half-open
        internal representation.
        """
        options = {"range": byte_range} if byte_range is not None else None
        return obs.get(self.backend, key, options=options)

    async def get_async(self, key: str, byte_range: tuple[int, int] | None = None, *, if_match=None):
        options = {"range": byte_range} if byte_range is not None else {}
        if if_match is not None:
            options["if_match"] = if_match
        return await obs.get_async(self.backend, key, options=options)

    def stream(self, key: str) -> Iterator[bytes]:
        return iter(self.get(key).stream(min_chunk_size=self.stream_min_chunk_bytes))

    def read_bytes(self, key: str) -> bytes:
        return bytes(self.get(key).bytes())

    def download(self, key: str, destination: Path) -> None:
        with destination.open("wb") as output:
            for chunk in self.stream(key):
                output.write(chunk)

    def list(self, prefix: str | None = None) -> list[dict]:
        return list(obs.list(self.backend, prefix=prefix).collect())

    def delete(self, key: str) -> None:
        try:
            obs.delete(self.backend, key)
        except FileNotFoundError:
            return
        except BaseError as error:
            raise OSError("Could not delete recording") from error
        self._prune_parents(key)

    def delete_many(self, keys: list[str]) -> None:
        for key in keys:
            self.delete(key)

    def delete_prefix(self, prefix: str) -> None:
        try:
            for batch in obs.list(self.backend, prefix=prefix):
                self.delete_many([meta["path"] for meta in batch])
        except BaseError as error:
            raise OSError("Could not list recordings for deletion") from error

    def generation(self) -> tuple[str | None, str | None]:
        try:
            result = self.get(GENERATION_KEY)
            return bytes(result.bytes()).decode("ascii"), result.meta["e_tag"]
        except FileNotFoundError:
            return None, None

    def set_generation(self, value: str, previous_etag: str | None) -> None:
        mode = {"e_tag": previous_etag} if previous_etag is not None else "create"
        obs.put(self.backend, GENERATION_KEY, value.encode("ascii"), mode=mode)

    def _prune_parents(self, key: str) -> None:
        if self.local_root is None:
            return
        parent = (self.local_root / key).parent
        while parent != self.local_root and parent.is_dir():
            try:
                parent.rmdir()
            except OSError:
                return
            parent = parent.parent

    def recording(self, trace_id: str, name: str) -> Recording:
        return Recording(self, f"{recording_namespace(trace_id)}/{name}", Path(name).suffix)

    def ensure_owner(self, store_id: str, *, claim: bool = True) -> None:
        """Check that the store belongs to ``store_id``.

        With ``claim`` the marker is created when missing; otherwise a missing
        marker means the bound store is absent (for example an unmounted
        volume) and startup must refuse.
        """
        owner = self._read_owner()
        if owner is None:
            if not claim:
                raise RecordingStoreMismatch(
                    "The recording store is missing its ownership marker; "
                    "refusing to serve a missing or unmounted store"
                )
            payload = json.dumps({"version": 1, "store_id": store_id}).encode()
            try:
                obs.put(self.backend, OWNER_KEY, payload, mode="create")
            except AlreadyExistsError:
                owner = self._read_owner()
                if owner is None or owner.get("store_id") != store_id:
                    raise RecordingStoreMismatch(
                        "The recording store already belongs to another Finchvox data directory"
                    )
            return
        if owner.get("store_id") != store_id:
            raise RecordingStoreMismatch(
                "The recording store already belongs to another Finchvox data directory"
            )

    def _read_owner(self) -> dict | None:
        try:
            payload = self.read_bytes(OWNER_KEY)
        except FileNotFoundError:
            return None
        try:
            owner = json.loads(payload)
        except (TypeError, ValueError) as error:
            raise RecordingStoreMismatch("The recording store ownership marker is invalid") from error
        if not isinstance(owner, dict) or not isinstance(owner.get("store_id"), str):
            raise RecordingStoreMismatch("The recording store ownership marker is invalid")
        return owner


def bind_recording_store(
    data_dir: Path, store: RecordingStore, *, existing: bool = False, isolated_restore: bool = False,
) -> RecordingStore:
    """Bind a data directory to one recording target and claim that target.

    The binding file contains no credentials. Rotating credentials is allowed;
    changing the backend, endpoint, bucket or prefix is refused before recovery
    or serving starts. A filesystem store may move with the data directory (a
    restore to another path) only when its ownership marker proves it is the
    same store; the binding is then rewritten to the new root.
    """
    data_dir.mkdir(parents=True, exist_ok=True)
    binding_path = data_dir / BINDING_FILE
    binding = None
    if binding_path.exists():
        try:
            binding = json.loads(binding_path.read_text(encoding="utf-8"))
        except (OSError, TypeError, ValueError) as error:
            raise RecordingStoreMismatch(
                f"Could not read {binding_path}; refusing to guess the recording store"
            ) from error
        if (
            not isinstance(binding, dict)
            or binding.get("version") != 1
            or not isinstance(binding.get("store_id"), str)
            or not isinstance(binding.get("target"), dict)
        ):
            raise RecordingStoreMismatch(
                f"Could not read {binding_path}; refusing to guess the recording store"
            )

    if binding is None:
        if isolated_restore:
            raise RecordingStoreMismatch("An isolated restore requires the backup's recording-store.json")
        if existing:
            raise RecordingStoreMismatch(f"An existing database requires its {BINDING_FILE}")
        if store._read_owner() is not None:
            raise RecordingStoreMismatch("The recording store already belongs to another Finchvox data directory")
        store_id = uuid4().hex
        binding = {"version": 1, "store_id": store_id, "target": store.identity, "claiming": True}
        _write_binding(binding_path, binding)
        store.ensure_owner(store_id)
    else:
        store_id = binding["store_id"]
        bound = binding["target"]
        same_kind = bound.get("kind") == store.identity.get("kind")
        moved = same_kind and store.identity.get("kind") == "filesystem" and bound != store.identity
        restored = (
            isolated_restore and same_kind and store.identity.get("kind") == "s3"
            and bound.get("prefix") != store.identity.get("prefix")
        )
        if (isolated_restore and not restored) or not same_kind or (bound != store.identity and not (moved or restored)):
            raise RecordingStoreMismatch(
                "This data directory is bound to a different recording store. "
                f"Expected {bound!r}, got {store.identity!r}."
            )
        store.ensure_owner(store_id, claim=binding.get("claiming") is True and not (moved or restored))
    if binding.get("claiming") or binding["target"] != store.identity:
        _write_binding(binding_path, {"version": 1, "store_id": store_id, "target": store.identity})

    store.store_id = store_id
    return store


def _write_binding(path: Path, value: dict) -> None:
    staged = tempfile.NamedTemporaryFile(  # noqa: SIM115 - close before replacing on Windows
        mode="w", encoding="utf-8", dir=path.parent, delete=False,
    )
    staged_path = Path(staged.name)
    try:
        with staged:
            json.dump(value, staged, sort_keys=True)
            staged.flush()
            os.fsync(staged.fileno())
        staged_path.replace(path)
    finally:
        staged_path.unlink(missing_ok=True)


@dataclass(frozen=True)
class RecordingStat:
    size: int
    last_modified: float | None
    backend_etag: str | None


@dataclass(frozen=True)
class Recording:
    """A published recording in a store, addressed by its immutable key."""

    store: RecordingStore
    key: str
    suffix: str
    content_addressed: bool = True

    def stat(self) -> RecordingStat:
        return _stat(self.store.head(self.key))

    async def stat_async(self) -> RecordingStat:
        return _stat(await self.store.head_async(self.key))

    def size(self) -> int:
        return self.stat().size

    def read_prefix(self, length: int) -> bytes:
        # A range read of an empty object fails in obstore, so check the size first.
        if not self.size():
            return b""
        return bytes(self.store.get(self.key, (0, length)).bytes())

    def stream(self) -> Iterator[bytes]:
        return self.store.stream(self.key)

    def save(self, destination: Path) -> None:
        self.store.download(self.key, destination)

    async def open_async(self, byte_range: tuple[int, int] | None = None, *, if_match=None):
        return await self.store.get_async(self.key, byte_range, if_match=if_match)

    def etag(self) -> str | None:
        digest = Path(self.key).stem
        return f'"{digest}"' if self.content_addressed and _ARTIFACT_DIGEST.fullmatch(digest) else None


def recording_from_path(path: Path) -> Recording:
    """Wrap a local fixture file in the same API as a stored recording."""
    return Recording(RecordingStore.local(path.parent), path.name, path.suffix, content_addressed=False)


def _stat(meta: dict) -> RecordingStat:
    modified = meta.get("last_modified")
    return RecordingStat(
        size=meta["size"],
        last_modified=modified.timestamp() if hasattr(modified, "timestamp") else None,
        backend_etag=meta.get("e_tag"),
    )


__all__ = [
    "BINDING_FILE",
    "OWNER_KEY",
    "Recording",
    "RecordingStat",
    "RecordingStore",
    "RecordingStoreMismatch",
    "bind_recording_store",
    "recording_from_path",
]
