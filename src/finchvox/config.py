"""Typed startup settings and the CLI's configuration resolution."""

import os
import re
from ipaddress import IPv6Address, ip_address
from pathlib import Path
from typing import Annotated, ClassVar, Literal
from urllib.parse import urlsplit

import yaml
from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    ValidationError,
    field_validator,
    model_validator,
)

BYTES_PER_MIB = 1024 * 1024


class _Settings(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", frozen=True, hide_input_in_errors=True)


class ServerSettings(_Settings):
    host: str = "127.0.0.1"
    http_port: Annotated[int, Field(ge=1, le=65535)] = 3000
    data_dir: Path = Field(default_factory=lambda: Path.home() / ".finchvox")
    shutdown_grace_seconds: Annotated[int, Field(ge=1, le=300)] = 5
    log_file: bool = True

    @model_validator(mode="before")
    @classmethod
    def _removed_grpc(cls, data):
        if isinstance(data, dict) and "grpc_port" in data:
            raise ValueError(
                "grpc_port was removed: Finchvox receives all uploads over HTTP(S) at "
                "http_port under /ingest. Delete this setting and point exporters at /ingest/otlp."
            )
        return data

    @field_validator("host")
    @classmethod
    def _host(cls, value):
        if re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9.-]{0,252}", value):
            return value
        ipv6 = value[1:-1] if value.startswith("[") and value.endswith("]") else value
        try:
            return str(IPv6Address(ipv6))
        except ValueError:
            raise ValueError("use a hostname or IP address without a scheme or port") from None

    @field_validator("data_dir", mode="before")
    @classmethod
    def _path(cls, value):
        if isinstance(value, str) and value.strip():
            return Path(value)
        return value


class CollectorSettings(_Settings):
    max_upload_mb: Annotated[int, Field(ge=1, le=4096)] = 1024

    @property
    def max_upload_bytes(self) -> int:
        return self.max_upload_mb * BYTES_PER_MIB


class S3Settings(_Settings):
    bucket: Annotated[str, Field(min_length=3, max_length=63, pattern=r"^[a-z0-9][a-z0-9.-]*[a-z0-9]$")] | None = None
    region: Annotated[str, Field(min_length=1, max_length=64, pattern=r"^[a-zA-Z0-9-]+$")] = "us-east-1"
    endpoint: str | None = None
    prefix: Annotated[str, Field(min_length=1, max_length=128, pattern=r"^[A-Za-z0-9_-]+$")] | None = None
    allow_http: bool = False
    request_timeout_seconds: Annotated[int, Field(ge=1, le=3600)] = 120
    connect_timeout_seconds: Annotated[int, Field(ge=1, le=120)] = 5

    @field_validator("endpoint")
    @classmethod
    def _endpoint(cls, value):
        if value is None:
            return None
        try:
            url = urlsplit(value)
            valid_port = url.port is None or url.port > 0
            valid = (
                url.scheme in {"http", "https"} and url.hostname and valid_port
                and url.path in {"", "/"} and not url.query and not url.fragment
                and not any(char.isspace() or char in "@?#\\" for char in value)
            )
        except ValueError:
            valid = False
        if not valid:
            raise ValueError("use an HTTP(S) origin without credentials, path, query, or fragment")
        return value

    @model_validator(mode="after")
    def _client_options(self):
        if self.endpoint and urlsplit(self.endpoint).scheme == "http" and not self.allow_http:
            raise ValueError("an HTTP endpoint requires allow_http: true")
        if self.connect_timeout_seconds > self.request_timeout_seconds:
            raise ValueError("connect_timeout_seconds must not exceed request_timeout_seconds")
        return self


class RecordingStoreSettings(_Settings):
    backend: Literal["local", "s3"] = "local"
    stream_min_chunk_kib: Annotated[int, Field(ge=1, le=1024)] = 64
    s3: S3Settings = Field(default_factory=S3Settings)

    @model_validator(mode="after")
    def _s3_target(self):
        if self.backend == "s3" and (self.s3.bucket is None or self.s3.prefix is None):
            raise ValueError("backend: s3 requires s3.bucket and a dedicated s3.prefix")
        return self


class MaintenanceSettings(_Settings):
    compression_interval_seconds: Annotated[int, Field(ge=10, le=3600)] = 60
    recording_reconcile_interval_seconds: Annotated[int, Field(ge=1, le=3600)] = 30
    pending_upload_check_seconds: Annotated[int, Field(ge=1, le=3600)] = 30
    pending_upload_max_age_seconds: Annotated[int, Field(ge=60, le=604800)] = 86400
    pending_upload_limit: Annotated[int, Field(ge=1, le=128)] = 8

    @model_validator(mode="after")
    def _pending_window(self):
        if self.pending_upload_check_seconds > self.pending_upload_max_age_seconds:
            raise ValueError("pending_upload_check_seconds must not exceed pending_upload_max_age_seconds")
        return self


class AccessSettings(_Settings):
    """How clients reach Finchvox. Accounts and permissions apply either way."""

    origin: str | None = None
    tls_certificate: str | None = None
    tls_private_key: str | None = None
    audit_max_mb: Annotated[int, Field(ge=1, le=1024)] = 32
    # The first admin, created at startup while no account exists, instead of the
    # printed setup code. The password comes directly or, like PostgreSQL's
    # POSTGRES_PASSWORD_FILE, from a file, so it needn't sit in a committed YAML.
    first_admin: str | None = None
    first_admin_password: str | None = None
    first_admin_password_file: str | None = None

    @model_validator(mode="after")
    def _first_admin(self):
        if self.first_admin_password is not None and self.first_admin_password_file is not None:
            raise ValueError("set access.first_admin_password or access.first_admin_password_file, not both")
        has_password = self.first_admin_password is not None or self.first_admin_password_file is not None
        if self.first_admin is None and has_password:
            raise ValueError("a first-admin password needs access.first_admin, the account name")
        if self.first_admin is not None and not has_password:
            raise ValueError("access.first_admin needs access.first_admin_password or access.first_admin_password_file")
        return self

    @model_validator(mode="after")
    def _origin(self):
        if (self.tls_certificate is None) != (self.tls_private_key is None):
            raise ValueError("access.tls_certificate and access.tls_private_key must be set together")
        if self.origin is None:
            return self
        try:
            url = urlsplit(self.origin)
            valid = (
                url.scheme in {"http", "https"} and url.hostname and url.netloc == url.netloc.lower()
                and url.port not in {0, 443} and url.path == "" and not url.query and not url.fragment
                and not any(char.isspace() or char in "@?#\\" for char in self.origin)
            )
        except ValueError:
            valid = False
        if not valid:
            raise ValueError("access.origin must be an HTTP(S) origin without a path, query, or fragment")
        if url.scheme == "https" and not self.tls_certificate:
            raise ValueError("an HTTPS access.origin requires both TLS files")
        if url.scheme == "http":
            if self.tls_certificate:
                raise ValueError("an HTTP access.origin cannot use TLS files")
            if not is_loopback_host(url.hostname):
                raise ValueError("an HTTP access.origin must use a loopback host")
        return self


def is_loopback_host(host: str | None) -> bool:
    if host == "localhost":
        return True
    try:
        return ip_address(host or "").is_loopback
    except ValueError:
        return False


class FinchvoxConfig(_Settings):
    version: Annotated[int, Field(ge=1, le=1)] = 1
    server: ServerSettings = Field(default_factory=ServerSettings)
    collector: CollectorSettings = Field(default_factory=CollectorSettings)
    recording_store: RecordingStoreSettings = Field(default_factory=RecordingStoreSettings)
    maintenance: MaintenanceSettings = Field(default_factory=MaintenanceSettings)
    access: AccessSettings = Field(default_factory=AccessSettings)

    @model_validator(mode="before")
    @classmethod
    def _renamed_shared(cls, data):
        if isinstance(data, dict) and "shared" in data:
            raise ValueError(
                "the shared section was renamed to access (FINCHVOX_SHARED__* is now FINCHVOX_ACCESS__*): "
                "accounts apply to every install, so the settings only describe how clients reach Finchvox"
            )
        return data

    @model_validator(mode="after")
    def _network_access(self):
        # A loopback bind is private to this machine, so its origin can be
        # derived. Any other bind is reachable from a network: the operator has
        # to state the browser-facing origin, and an HTTP origin must be a
        # loopback one (see AccessSettings). A container binds 0.0.0.0 while
        # publishing only to 127.0.0.1, which that explicit HTTP origin covers.
        if not is_loopback_host(self.server.host) and self.access.origin is None:
            raise ValueError(
                "server.host is not loopback, so access.origin is required: state the "
                "address clients use (http://127.0.0.1:PORT for a loopback-only publish)"
            )
        return self

    def public_origin(self, host: str, port: int) -> str:
        """The canonical origin browsers and clients use to reach this process."""
        return self.public_origins(host, port)[0]

    def public_origins(self, host: str, port: int) -> tuple[str, ...]:
        """Every origin Finchvox answers on, canonical first.

        A loopback HTTP listener is reachable as ``localhost``, ``127.0.0.1``
        and ``[::1]``; the browser sends the spelling that was typed, so all of
        them are served. Each is still a loopback name, so a hostile DNS entry
        pointing at this machine cannot match one.
        """
        origin = self.access.origin
        if origin is not None:
            primary = origin
        else:
            display = f"[{host}]" if ":" in host and not host.startswith("[") else host
            scheme = "https" if self.access.tls_certificate else "http"
            primary = f"{scheme}://{display}:{port}"
        if urlsplit(primary).scheme != "http" or not is_loopback_host(urlsplit(primary).hostname):
            return (primary,)
        others = (
            f"http://{name}:{port}" for name in ("localhost", "127.0.0.1", "[::1]")
        )
        return (primary, *(name for name in others if name != primary))


class ConfigurationError(ValueError):
    """Configuration could not be read or validated."""


def verify_s3_endpoint_environment() -> None:
    # obstore also reads these variables. Require one source for the endpoint
    # so the endpoint used by obstore cannot diverge from the bound identity.
    for name in ("AWS_ENDPOINT_URL_S3", "AWS_ENDPOINT_URL", "AWS_ENDPOINT"):
        if os.environ.get(name):
            raise ConfigurationError(f"Unset {name}; configure the endpoint via recording_store.s3.endpoint")


class _UniqueKeyLoader(yaml.SafeLoader):
    # Use true/false, not PyYAML's YAML 1.1 aliases such as yes, no, and off.
    yaml_implicit_resolvers: ClassVar[dict] = {
        key: [(tag, pattern) for tag, pattern in resolvers if tag != "tag:yaml.org,2002:bool"]
        for key, resolvers in yaml.SafeLoader.yaml_implicit_resolvers.items()
    }

    def compose_node(self, parent, index):
        if self.check_event(yaml.AliasEvent):
            raise ConfigurationError(f"line {self.peek_event().start_mark.line + 1}: YAML aliases are not supported")
        return super().compose_node(parent, index)

    def construct_mapping(self, node, deep=False):
        mapping = {}
        for key_node, value_node in node.value:
            key = self.construct_object(key_node, deep=deep)
            if not isinstance(key, str):
                raise ConfigurationError(f"line {key_node.start_mark.line + 1}: expected a string key")
            if key in mapping:
                raise ConfigurationError(f"line {key_node.start_mark.line + 1}: duplicate YAML key {key!r}")
            mapping[key] = self.construct_object(value_node, deep=deep)
        return mapping


_UniqueKeyLoader.add_implicit_resolver(
    "tag:yaml.org,2002:bool", re.compile(r"^(?:true|false)$", re.IGNORECASE), "tTfF",
)


def _load_yaml(path: Path) -> dict:
    try:
        loader = _UniqueKeyLoader(path.read_text(encoding="utf-8"))
        try:
            node = loader.get_single_node()
            data = loader.construct_document(node) if node is not None else {}
        finally:
            loader.dispose()
    except ConfigurationError as error:
        raise ConfigurationError(f"{path}: {error}") from None
    except (yaml.YAMLError, RecursionError, ValueError) as error:
        mark = getattr(error, "problem_mark", None)
        where = f":{mark.line + 1}:{mark.column + 1}" if mark is not None else ""
        raise ConfigurationError(f"{path}{where}: invalid or unsupported YAML") from None
    except (OSError, UnicodeError) as error:
        raise ConfigurationError(f"{path}: could not read configuration ({error})") from None
    if not isinstance(data, dict):
        raise ConfigurationError(f"{path}: expected a YAML mapping")
    return data


def _leaves(data, parent=()):
    for key, value in data.items():
        location = (*parent, key)
        if isinstance(value, dict):
            yield from _leaves(value, location)
        else:
            yield location, value


def resolve_config(
    path: Path | None = None, *, overrides: dict[tuple[str, ...], object] | None = None,
) -> tuple[FinchvoxConfig, dict[str, str]]:
    """Resolve CLI > environment > YAML > typed defaults without opening stores."""
    if path is not None:
        path = path.expanduser().absolute()
    data = _load_yaml(path) if path is not None else {}
    defaults = dict(_leaves(FinchvoxConfig().model_dump()))
    sources = dict.fromkeys(defaults, "default")
    sources.update(dict.fromkeys((key for key, _ in _leaves(data)), "yaml"))

    env_fields = {"FINCHVOX_" + "__".join(key).upper(): key for key in defaults}
    for name, value in os.environ.items():
        if name.startswith("FINCHVOX_SHARED__"):
            raise ConfigurationError(f"{name}: renamed to FINCHVOX_ACCESS__{name.removeprefix('FINCHVOX_SHARED__')}")
        if name.startswith("FINCHVOX_") and "__" in name and name not in env_fields:
            raise ConfigurationError(f"{name}: unknown Finchvox configuration variable")
        if name in env_fields:
            key = env_fields[name]
            default = defaults[key]
            if isinstance(default, bool):
                value = {"true": True, "false": False}.get(value.lower(), value)
            elif type(default) is int and re.fullmatch(r"[+-]?[0-9]{1,10}", value):
                value = int(value)
            _override(data, key, value)
            sources[key] = "environment"

    for key, value in (overrides or {}).items():
        _override(data, key, value)
        sources[key] = "cli"

    try:
        config = FinchvoxConfig.model_validate(data)
        data_dir = config.server.data_dir.expanduser()
        if path is not None and sources[("server", "data_dir")] == "yaml":
            data_dir = path.parent / data_dir
        config = config.model_copy(update={"server": config.server.model_copy(
            update={"data_dir": data_dir.resolve()},
        )})
        # A file path written in the YAML is relative to the YAML file.
        file_paths = {}
        for field in ("tls_certificate", "tls_private_key", "first_admin_password_file"):
            if value := getattr(config.access, field):
                location = Path(value).expanduser()
                if path is not None and sources[("access", field)] == "yaml":
                    location = path.parent / location
                file_paths[field] = str(location.resolve())
        if file_paths:
            config = config.model_copy(update={"access": config.access.model_copy(update=file_paths)})
    except ValidationError as error:
        errors = []
        for item in error.errors(include_input=False, include_context=False, include_url=False):
            key = item["loc"]
            field = ".".join(map(str, key)) or "configuration"
            source = sources.get(key)
            if source == "environment":
                field += f" (FINCHVOX_{field.upper().replace('.', '__')})"
            elif path is not None and source != "cli":
                field += f" ({path})"
            errors.append(f"{field}: {item['msg']}")
        raise ConfigurationError("\n".join(errors)) from None
    except (OSError, RuntimeError, ValueError):
        raise ConfigurationError("server.data_dir: use a resolvable filesystem path") from None
    if config.recording_store.backend == "s3":
        verify_s3_endpoint_environment()
    return config, {".".join(key): sources[key] for key in defaults}


def _override(data, key, value):
    for part in key[:-1]:
        child = data.setdefault(part, {})
        if not isinstance(child, dict):
            raise ConfigurationError(f"{'.'.join(key)}: section {part} must be a mapping")
        data = child
    data[key[-1]] = value
