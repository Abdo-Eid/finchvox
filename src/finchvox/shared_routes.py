"""Authorization for every request, and the browser's account pages."""

import json
import logging
import re
import secrets
import time
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from threading import Lock
from typing import Annotated
from urllib.parse import urlencode, urlsplit

import anyio
from fastapi import Form, HTTPException, Query, Request
from fastapi.encoders import jsonable_encoder
from fastapi.exception_handlers import request_validation_exception_handler
from fastapi.exceptions import RequestValidationError
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from jinja2 import Environment, FileSystemLoader
from loguru import logger
from pydantic import BaseModel, Field
from starlette.concurrency import run_in_threadpool

from finchvox.analysis_types import API_PREFIX
from finchvox.collector.ingest_routes import connection_settings
from finchvox.shared_accounts import (
    BROWSER_SESSION_SECONDS,
    CLI_TOKEN,
    CONTENT_KEY,
    TIMING_KEY,
    AccountError,
    account_name,
    secret_digest,
)

COOKIE = "__Host-finchvox"
_READ = {"GET", "HEAD"}
_REPLAY = re.compile(
    r"/api/sessions/([^/]+)/(trace|raw|logs|conversation|exceptions|audio/status|metrics|download|environment)"
)
# The stable reads of one call's content, for integrations. Same permission as
# replay: a browser sign-in or a content key, never a timing key.
_CALL_CONTENT = re.compile(r"/api/v1/sessions/([^/]+)/(transcript|exchanges|audio)")
# Routes that return a call's content (transcript, tool payloads, logs, audio).
# Timing-only views (metrics, environment, audio/status) are not content reads.
_CONTENT = {"trace", "raw", "logs", "conversation", "exceptions"}
# One content_read per account and call in this window: the replay page alone
# makes many requests, and an audio player asks for many ranges.
CONTENT_READ_WINDOW_SECONDS = 15 * 60
# Raise when an audit line's fields change meaning; adding a field keeps it.
AUDIT_FORMAT = 1
_PAGE = re.compile(r"/sessions/([^/]+)")
_SPAN = re.compile(r"/api/v1/sessions/[^/]+/spans(?:/[^/]+)?")
_SUMMARY = re.compile(r"/api/v1/sessions/([^/]+)/summary")
_SESSION = re.compile(r"/api/sessions/([^/]+)")
# LiveKit's SDK cannot send a Finchvox header, so its base URL carries the
# upload credential: LIVEKIT_OBSERVABILITY_URL=<origin>/ingest/livekit/<token>.
_PATH_CREDENTIAL = re.compile(r"/ingest/livekit/([^/]*)(/observability/.*)")
_PUBLIC_FORMS = {"/auth/sign-in", "/auth/setup", "/auth/invite", "/auth/reset"}
_ASSISTANTS = "/settings/assistants"
_ASSISTANT_STATUS = f"{_ASSISTANTS}/status"
_PRIVATE_FORMS = {"/auth/sign-out", "/auth/cli", _ASSISTANTS}
_ASSISTANT_ACCESS = {"numbers": TIMING_KEY, "everything": CONTENT_KEY}
_ASSISTANT_CLIENTS = {
    "claude": "Claude Code", "opencode": "OpenCode", "codex": "ChatGPT desktop or Codex",
    "script": "A script or another program",
}


class FailedSignIns:
    """Sign-in attempts per account name over the last minute, cleared by a correct password.

    Counted per name, not for the whole server, so failures on one account only
    slow that account: nobody can lock the whole team out of signing in. An
    attempt counts when it arrives, before its password is checked, so attempts
    sent at the same moment can't all slip under the limit. Names that aren't
    valid account names share one entry, and the oldest names are forgotten past
    ``tracked``, so made-up names can't grow memory.
    """

    def __init__(self, limit: int = 10, window: float = 60, tracked: int = 10_000):
        self.limit, self.window, self.tracked = limit, window, tracked
        self.lock = Lock()
        self.failures: dict[str, list[float]] = {}

    @staticmethod
    def key(username: str) -> str:
        try:
            return account_name(username)
        except AccountError:
            return ""

    def attempt(self, key: str) -> None:
        """Count an attempt, or refuse it once the name has used up the minute's limit."""
        with self.lock:
            now = time.monotonic()
            # Re-inserted, so the dict's order is least recently tried first.
            recent = [seen for seen in self.failures.pop(key, []) if now - seen < self.window]
            if len(recent) >= self.limit:
                self.failures[key] = recent
                raise HTTPException(429, "Try again in one minute.")
            self.failures[key] = [*recent, now]
            while len(self.failures) > self.tracked:
                del self.failures[next(iter(self.failures))]

    def succeeded(self, key: str) -> None:
        with self.lock:
            self.failures.pop(key, None)


def cookie(origin: str) -> tuple[str, bool]:
    """The browser cookie name and Secure flag for this origin.

    ``__Host-`` cookies must be Secure, so loopback HTTP uses an ordinary name.
    A browser only sends the cookie to the origin that set it either way.
    """
    secure = urlsplit(origin).scheme == "https"
    return (COOKIE if secure else "finchvox"), secure


def _operation(method: str, path: str) -> tuple[str, str | None, str | None]:
    if method in _READ and path.startswith(("/css/", "/js/", "/images/", "/lib/")):
        return "public", None, None
    if (method == "GET" and path in {"/health", "/favicon.ico"}) or (
        method in {"GET", "POST"} and path in _PUBLIC_FORMS
    ):
        # Setup and invites sign the new account in, so they are audited like sign-in.
        signs_in = method == "POST" and path in {"/auth/sign-in", "/auth/setup", "/auth/invite"}
        return "public", "sign_in" if signs_in else None, None
    if method == "POST" and path == "/auth/cli/exchange":
        return "public", None, None
    if method in {"GET", "POST", "PUT"} and path.startswith("/ingest/"):
        # Every ingest route writes evidence for the credential's deployment
        # (or reports which deployment that is); the router owns the exact paths.
        return "upload", None, None
    if method == "POST" and path == "/auth/cli/logout":
        return "timing", "cli_sign_out", None
    if method == "POST" and path == "/api/v1/query":
        return "timing", "timing_query", None
    if method in {"POST", "GET", "DELETE"} and path == "/mcp":
        return "timing", None, None
    if method in _READ and (match := _CALL_CONTENT.fullmatch(path)):
        return "browser", "content_read", match[1]
    if method == "GET" and (path == "/api/v1/catalog" or _SPAN.fullmatch(path)):
        return "timing", None, None
    if method == "GET" and (match := _SUMMARY.fullmatch(path)):
        return "timing", None, match[1]
    if method == "POST" and path == "/api/sessions/upload":
        return "operator", "zip_import", None
    if method == "DELETE" and (match := _SESSION.fullmatch(path)):
        return "operator", "deletion", match[1]
    if (method in {"GET", "POST"} and path in {"/settings/team", "/settings/connect"}) or (
        method == "GET" and path == "/api/settings/server"
    ):
        return "operator", "team_change" if method == "POST" else None, None
    if method == "GET" and (match := _PAGE.fullmatch(path)):
        return "browser", "replay_open", match[1]
    if method == "GET" and (match := _REPLAY.fullmatch(path)):
        action = "zip_download" if match[2] == "download" else "content_read" if match[2] in _CONTENT else None
        return "browser", action, match[1]
    if method == "GET" and path in {
        "/", "/settings", _ASSISTANTS, _ASSISTANT_STATUS, "/api/sessions", "/api/access", "/auth/cli", "/openapi.json",
    } or (
        method == "POST" and path in _PRIVATE_FORMS
    ):
        return "browser", "assistant_key_change" if method == "POST" and path == _ASSISTANTS else None, None
    return "closed", None, None


class RedactAccessLog(logging.Filter):
    """Keep one-time codes and path credentials out of uvicorn's access log.

    The middleware already strips a well-formed LiveKit path credential; this
    also covers malformed ingest paths and the ``code`` in invite and reset links.
    """

    _SECRETS = (
        (re.compile(r"(/ingest/livekit/)(?!observability/)[^/?]+"), r"\1[redacted]"),
        (re.compile(r"([?&](?:code|state|challenge)=)[^&]*"), r"\1[redacted]"),
    )

    def filter(self, record: logging.LogRecord) -> bool:
        args = record.args
        if isinstance(args, tuple) and len(args) > 2 and isinstance(args[2], str):
            path = args[2]
            for pattern, replacement in self._SECRETS:
                path = pattern.sub(replacement, path)
            record.args = (*args[:2], path, *args[3:])
        return True


def bearer(request: Request) -> str:
    kind, _, value = request.headers.get("authorization", "").partition(" ")
    return value if kind.lower() == "bearer" else ""


class AuditLog:
    def __init__(self, directory, max_bytes):
        self.directory = directory
        self.max_bytes = max_bytes
        self.lock = Lock()
        self.failed = False
        self._read_lock = Lock()
        self._content_reads: dict[tuple[str, str, str | None], float] = {}
        self.prune()

    def prune(self):
        self._write(None)

    def _write(self, event):
        now = datetime.now(UTC)
        with self.lock:
            try:
                self.directory.mkdir(exist_ok=True)
                cutoff = (now.date() - timedelta(days=29)).isoformat()
                date = now.date().isoformat()
                files = []
                for path in sorted(self.directory.glob("????-??-??-????????.jsonl")):
                    if path.name[:10] < cutoff:
                        path.unlink()
                    else:
                        files.append((path, path.stat().st_size))
                line = (
                    # "version" is the line format, for tools that ship the audit log.
                    (json.dumps({"version": AUDIT_FORMAT, "time": now.isoformat(), **event}, ensure_ascii=True)
                     + "\n").encode()
                    if event is not None else b""
                )
                total = sum(size for _, size in files) + len(line)
                latest, latest_size = files[-1] if files else (None, 0)
                for path, size in files:
                    if total <= self.max_bytes:
                        break
                    path.unlink()
                    total -= size
                if event is not None:
                    if latest and latest.name.startswith(date) and latest_size + len(line) <= self.max_bytes // 8:
                        today = latest
                    else:
                        number = int(latest.stem[-8:]) + 1 if latest and latest.name.startswith(date) else 1
                        today = self.directory / f"{date}-{number:08d}.jsonl"
                    with today.open("ab") as output:
                        output.write(line)
            except OSError:
                if not self.failed:
                    logger.exception("Finchvox audit log cannot be written")
                self.failed = True
            else:
                if self.failed and event is not None:
                    logger.info("Finchvox audit logging recovered")
                    self.failed = False

    def record(self, identity, action, call_id, status, *, key_id=None, key_name=None):
        if action in {"replay_open", "content_read"} and not self._first_read(action, identity, call_id, key_id):
            return
        safe_id = call_id if call_id and re.fullmatch(r"[A-Za-z0-9_-]{1,256}", call_id) else None
        event = {"identity": identity, "action": action, "call_id": safe_id, "status": status}
        if key_id is not None:
            event.update(key_id=key_id, key_name=key_name)
        self._write(event)

    def _first_read(self, action, name, call_id, key_id=None) -> bool:
        """Whether this replay open or content read starts a new audit window.

        Opening the replay page is always recorded and starts the window, so the
        page's own content requests don't add lines; reads through the API alone
        are recorded once per window. Each named key has its own window, so a
        second key reading the same call is still recorded."""
        with self._read_lock:
            now = time.monotonic()
            if len(self._content_reads) > 10_000:
                self._content_reads = {
                    key: seen for key, seen in self._content_reads.items() if now - seen < CONTENT_READ_WINDOW_SECONDS
                }
            key = (name, call_id, key_id)
            seen = self._content_reads.get(key)
            if action == "content_read" and seen is not None and now - seen < CONTENT_READ_WINDOW_SECONDS:
                return False
            self._content_reads[key] = now
            return True


class SharedAccess:
    """Check access before routing or parsing an upload body."""

    def __init__(self, app, *, accounts, audit, origins):
        self.app = app
        self.accounts = accounts
        self.audit = audit
        self.origins = frozenset(origins)
        # The canonical origin is what links and messages name.
        self.origin = origins[0]
        self.hosts = frozenset(urlsplit(origin).netloc for origin in origins)
        self.secure = urlsplit(self.origin).scheme == "https"
        self.cookie, _ = cookie(self.origin)

    async def _numbers_only(self, request) -> bool:
        """Whether an /api/ request carries a valid key or CLI sign-in that reads numbers only."""
        if not request.url.path.startswith("/api/") or not (key := bearer(request)):
            return False
        for purpose in (TIMING_KEY, CLI_TOKEN):
            if await run_in_threadpool(self.accounts.identify, key, purpose) is not None:
                return True
        return False

    async def __call__(self, scope, receive, send):
        if scope["type"] == "websocket":
            await send({"type": "websocket.close", "code": 1008})
            return
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        path, method = scope["path"], scope["method"]
        if path == "/health" and method == "GET":
            await self.app(scope, receive, send)
            return
        upload_token = None
        if match := _PATH_CREDENTIAL.fullmatch(path):
            # Rewrite in place: routing, error messages and uvicorn's access log
            # all read this scope, and none of them may see the credential.
            upload_token = match[1]
            path = scope["path"] = "/ingest/livekit" + match[2]
            scope["raw_path"] = path.encode()
        request = Request(scope)
        if scope["scheme"] != ("https" if self.secure else "http") or request.headers.get("host") not in self.hosts:
            await JSONResponse({"detail": f"Use the configured origin {self.origin}."}, 400)(scope, receive, send)
            return
        role, action, call_id = _operation(method, path)
        identity = None
        response = None
        credential_purpose = role
        if role == "closed":
            response = JSONResponse({"detail": "Not found"}, 404)
        elif role in {"browser", "operator"}:
            identity = await run_in_threadpool(self.accounts.identify, request.cookies.get(self.cookie, ""), "browser")
            # A content key reads what its account's replay page reads, and nothing else:
            # no pages, no writes, no operator routes. It needs no Origin header or cookie.
            if identity is None and role == "browser" and method in _READ and path.startswith("/api/") and (
                key := bearer(request)
            ):
                identity = await run_in_threadpool(self.accounts.identify, key, CONTENT_KEY)
                if identity is not None:
                    credential_purpose = CONTENT_KEY
                    # Even an operator's key reads as a teammate: it never gets operator-only data.
                    identity = replace(identity, operator=False)
            if identity is None:
                if method == "GET" and not path.startswith("/api/") and path != _ASSISTANT_STATUS:
                    setup = await run_in_threadpool(self.accounts.needs_setup)
                    query = urlencode({"next": request.url.path + ("?" + request.url.query if request.url.query else "")})
                    response = RedirectResponse("/auth/setup" if setup else "/auth/sign-in?" + query, 303)
                elif await self._numbers_only(request):
                    # A valid key that can't read call content: 403, so a client doesn't take it for a dead key.
                    response = JSONResponse({"detail": "This needs an Everything key or a browser sign-in; "
                                                       "a Numbers only key can't read call content."}, 403)
                else:
                    response = JSONResponse({"detail": "Browser sign-in required."}, 401)
            elif role == "operator" and not identity.operator:
                response = JSONResponse({"detail": "Operator access required."}, 403)
        elif role in {"timing", "upload"}:
            # A path credential replaces the header: the LiveKit SDK sends its
            # own LiveKit token there, which means nothing to Finchvox.
            token = upload_token if upload_token is not None else bearer(request)
            if role == "upload":
                identity = await run_in_threadpool(self.accounts.identify, token, "upload")
            else:
                identity = await run_in_threadpool(self.accounts.identify, token, CLI_TOKEN)
                credential_purpose = CLI_TOKEN
            if role == "timing" and identity is None and path != "/auth/cli/logout":
                identity = await run_in_threadpool(self.accounts.identify, bearer(request), TIMING_KEY)
                if identity is not None:
                    credential_purpose = TIMING_KEY
                else:
                    # A content key already reads transcripts and audio, so the
                    # read-only analysis routes give it nothing more sensitive.
                    identity = await run_in_threadpool(self.accounts.identify, bearer(request), CONTENT_KEY)
                    if identity is not None:
                        credential_purpose = CONTENT_KEY
                        identity = replace(identity, operator=False)
            if role == "timing" and identity is None and path.startswith("/api/v1/") and not bearer(request):
                # A signed-in person asks the same questions in the browser that
                # their keys can. MCP stays key-only: it is for assistants.
                identity = await run_in_threadpool(
                    self.accounts.identify, request.cookies.get(self.cookie, ""), "browser",
                )
                if identity is not None:
                    credential_purpose = "browser"
                    # Every method that isn't a read needs the same origin, so a
                    # future write route under /api/v1 can't take the cookie alone.
                    if method not in _READ and request.headers.get("origin") not in self.origins:
                        response = JSONResponse({"detail": "Same-origin request required."}, 403)
            if identity is None:
                detail = ("Check your Finchvox assistant key or create a new one in Settings → Connect an assistant."
                          if path == "/mcp" else f"{role.capitalize()} credential required.")
                response = JSONResponse({"detail": detail}, 401)

        if method in {"POST", "DELETE"} and role not in {"timing", "upload", "closed"} and (
            path != "/auth/cli/exchange" and request.headers.get("origin") not in self.origins
        ):
            response = JSONResponse({"detail": "Same-origin request required."}, 403)
        if response is not None:
            await run_in_threadpool(
                self.audit.record, identity.name if identity else None, "denied", call_id, response.status_code,
            )
            response.headers["Cache-Control"] = "no-store"
            await response(scope, receive, send)
            return

        request.state.identity = identity
        request.state.credential_purpose = credential_purpose
        key_id = identity.credential_id if identity else None
        key_name = identity.credential_name if identity else None
        request.state.credential_id = key_id
        request.state.credential_name = key_name
        if key_id is not None and path != "/mcp":
            await run_in_threadpool(self.accounts.mark_key_used, identity)
        if role == "timing":
            # Pages and cursors belong to the credential that asked.
            request.state.analysis_scope = secret_digest(
                request.cookies.get(self.cookie, "") if credential_purpose == "browser" else bearer(request)
            )
        # The audit names the account either way and says when a key, not the browser, read the call.
        audit_name = f"{identity.name} (content key)" if credential_purpose == CONTENT_KEY else None
        async def send_response(message):
            if message["type"] == "http.response.start":
                if path == "/mcp" and key_id is not None and 200 <= message["status"] < 300:
                    await run_in_threadpool(self.accounts.mark_key_used, identity)
                if role != "public" or path.startswith("/auth/"):
                    headers = [(key, value) for key, value in message["headers"] if key != b"cache-control"]
                    # Browsers can send an opaque Origin for form submissions
                    # under no-referrer. Send only the origin, never a code URL.
                    headers.extend([
                        (b"cache-control", b"no-store"), (b"referrer-policy", b"strict-origin"),
                        (b"x-frame-options", b"DENY"), (b"x-content-type-options", b"nosniff"),
                    ])
                    message["headers"] = headers
                audited_action = action
                if getattr(request.state, "audit_content_read", False):
                    audited_action = "content_read"
                if audited_action:
                    name = getattr(request.state, "signed_in", None) or audit_name or (
                        identity.name if identity else None
                    )
                    audited_id, audited_name = getattr(request.state, "changed_key", (key_id, key_name))
                    await run_in_threadpool(
                        self.audit.record, name, audited_action, call_id, message["status"],
                        key_id=audited_id, key_name=audited_name,
                    )
            await send(message)

        await self.app(scope, receive, send_response)


_TEXT = Annotated[str, Form(max_length=4096)]


# Account pages are Jinja2 templates in finchvox/templates. Autoescape is on, so
# every name, message and code is escaped without a call at each use.
_TEMPLATES = Environment(
    loader=FileSystemLoader(Path(__file__).parent / "templates"),
    autoescape=True, trim_blocks=True, lstrip_blocks=True,
)


def _page(template, title, *, status=200, cli_callback=False, script="/js/sign-in.js",
          eyebrow="Finchvox", signed_in=False, **context):
    """Render an account page. Only the CLI consent page may post to the CLI's loopback callback."""
    form_destinations = "'self' http://127.0.0.1:*" if cli_callback else "'self'"
    html = _TEMPLATES.get_template(template).render(
        title=title, script=script, eyebrow=eyebrow, signed_in=signed_in, **context,
    )
    return HTMLResponse(html, status, headers={
        "Content-Security-Policy": (
            f"default-src 'none'; script-src 'self'; style-src 'self'; img-src 'self'; connect-src 'self'; "
            f"form-action {form_destinations}; frame-ancestors 'none'; base-uri 'none'"
        ),
    })


def _sign_in_target(target):
    try:
        url = urlsplit(target)
    except ValueError:
        return "/"
    if (not url.netloc and not url.scheme and not target.startswith("//") and "\\" not in target
            and not any(ord(char) <= 32 for char in target)
            and (url.path == "/auth/cli" or _PAGE.fullmatch(url.path))):
        return target
    return "/"


_AUTH_TITLES = {
    "setup": "Create first admin", "sign-in": "Sign in", "invite": "Accept invitation", "reset": "Reset password",
}


def _browser_form(purpose, *, code="", target="/", error=""):
    return _page("auth.html", _AUTH_TITLES[purpose], status=400 if error else 200,
                 purpose=purpose, code=code, target=target, error=error)


class Exchange(BaseModel):
    code: str = Field(max_length=64)
    verifier: str = Field(max_length=64)


def _assistant_setup(client: str, origin: str, token: str) -> dict:
    url = origin + "/mcp"
    headers = {"Authorization": f"Bearer {token}"}
    if client == "claude":
        config = {"mcpServers": {"finchvox": {"type": "http", "url": url, "headers": headers}}}
        return {"file": "~/.claude.json", "block": json.dumps(config, indent=2)}
    if client == "opencode":
        # The layout tested with OpenCode 2.6.1; older versions use another one.
        config = {"mcp": {"servers": {"finchvox": {
            "type": "remote", "url": url, "headers": headers, "oauth": False,
        }}}}
        return {"file": "~/.config/opencode/opencode.json", "block": json.dumps(config, indent=2)}
    if client == "codex":
        return {
            "file": "~/.codex/config.toml",
            "block": (
                f'[mcp_servers.finchvox]\nurl = {json.dumps(url)}\n'
                f'http_headers = {{ Authorization = "Bearer {token}" }}\ntool_timeout_sec = 300'
            ),
        }
    return {"block": f"FINCHVOX_API_KEY={token}"}


def _relative_time(seconds: int) -> str:
    for size, label in ((86400, "day"), (3600, "hour"), (60, "minute")):
        amount = seconds // size
        if amount:
            return f"{amount} {label}" + ("s" if amount != 1 else "")
    return "less than a minute"


def register_shared_routes(app, accounts, audit, origin):
    failed_sign_ins = FailedSignIns()
    # Password checks get two threads of their own. A sign-in waiting for one is a
    # suspended coroutine, so a flood of guesses can't hold the shared thread pool
    # that uploads and replay also run on.
    password_threads = anyio.CapacityLimiter(2)
    cookie_name, secure = cookie(origin)

    @app.exception_handler(RequestValidationError)
    async def validation_error(request, error):
        if request.url.path.startswith("/auth/") or request.url.path in {
            "/settings/team", _ASSISTANTS, _ASSISTANT_STATUS, "/settings/connect",
        }:
            return JSONResponse({"detail": "Invalid access request."}, 422)
        if request.url.path.startswith(f"{API_PREFIX}/"):  # The same code as analysis_routes' errors.
            return JSONResponse({"detail": jsonable_encoder(error.errors()), "code": "invalid_request"}, 422)
        return await request_validation_exception_handler(request, error)

    def signed_in(request, token, target):
        """Start a browser session: the same cookie for sign-in, setup and invites."""
        identity = accounts.identify(token, "browser")
        request.state.signed_in = identity.name if identity else None
        response = RedirectResponse(target, 303)
        response.set_cookie(
            cookie_name, token, max_age=BROWSER_SESSION_SECONDS, httponly=True, secure=secure, samesite="strict",
        )
        return response

    @app.post("/auth/sign-in", max_body_size=16_384)
    async def sign_in(request: Request, username: _TEXT, password: _TEXT, next: _TEXT = "/"):
        key = failed_sign_ins.key(username)
        failed_sign_ins.attempt(key)
        target = _sign_in_target(next)

        def check_password():
            try:
                token = accounts.login(username, password)
            except AccountError:
                return _browser_form("sign-in", target=target, error="Sign-in failed.")
            failed_sign_ins.succeeded(key)
            return signed_in(request, token, target)

        return await anyio.to_thread.run_sync(check_password, limiter=password_threads)

    @app.post("/auth/sign-out", max_body_size=1024)
    def sign_out(request: Request):
        accounts.revoke(request.cookies.get(cookie_name, ""), "browser")
        response = RedirectResponse("/auth/sign-in", 303)
        response.delete_cookie(cookie_name, secure=secure, httponly=True, samesite="strict")
        return response

    @app.get("/auth/cli")
    def cli_form(port: int, state: str, challenge: str):
        return _page("cli.html", "Allow timing access?", cli_callback=True, eyebrow="Finchvox CLI",
                     port=port, state=state, challenge=challenge)

    @app.post("/auth/cli", max_body_size=4096)
    def cli_authorize(request: Request, port: Annotated[int, Form(ge=1, le=65535)], state: _TEXT, challenge: _TEXT):
        try:
            code = accounts.cli_code(request.cookies.get(cookie_name, ""), challenge)
        except AccountError as error:
            raise HTTPException(400, str(error)) from error
        return RedirectResponse(f"http://127.0.0.1:{port}/callback?{urlencode({'code': code, 'state': state})}", 303)

    @app.post("/auth/cli/exchange", max_body_size=4096)
    def exchange(payload: Exchange):
        try:
            return {"token": accounts.cli_exchange(payload.code, payload.verifier)}
        except AccountError as error:
            raise HTTPException(400, str(error)) from error

    @app.post("/auth/cli/logout", max_body_size=1024)
    def cli_logout(request: Request):
        accounts.revoke(bearer(request), CLI_TOKEN)
        return {"revoked": True}

    @app.get("/auth/{purpose}")
    def auth_form(purpose: str, code: str = "", next: str = "/"):
        if purpose not in {"sign-in", "setup", "invite", "reset"}:
            raise HTTPException(404)
        if purpose in {"sign-in", "setup"} and accounts.needs_setup() != (purpose == "setup"):
            return RedirectResponse("/auth/setup" if purpose == "sign-in" else "/auth/sign-in", 303)
        return _browser_form(purpose, code=code, target=_sign_in_target(next))

    @app.post("/auth/{purpose}", max_body_size=16_384)
    def redeem(request: Request, purpose: str, code: _TEXT, password: _TEXT, username: _TEXT = ""):
        if purpose not in {"setup", "reset", "invite"}:
            raise HTTPException(404)
        # Not limited: a code is a 32-byte random token, checked before any
        # password hashing, so a wrong one costs one lookup and can't be guessed.
        try:
            name = accounts.redeem(purpose, code, username, password)
        except AccountError as error:
            return _browser_form(purpose, code=code, error=str(error))
        if purpose == "reset":
            # A reset revoked every session; the person proves the new password by signing in.
            return RedirectResponse("/auth/sign-in", 303)
        # The person just chose this password, so sign them in with it.
        token = accounts.login(name, password)
        return signed_in(request, token, "/settings/connect" if purpose == "setup" else "/")

    def team_page(notice=None, status=200):
        """`notice` is one of: error, link (with name and expires), settings, or stopped."""
        return _page("team.html", "Team", script="/js/connect.js", eyebrow="Settings", signed_in=True,
                     status=status, people=accounts.team(), agents=accounts.deployments(),
                     audit_failed=audit.failed, notice=notice or {})

    @app.get("/settings/team")
    def team():
        return team_page()

    @app.post("/settings/team", max_body_size=4096)
    def change_team(username: _TEXT, action: _TEXT):
        try:
            if action == "add-uploader":
                # The add form never replaces: that is the listed row's Replace button.
                if account_name(username) in accounts.deployments():
                    raise AccountError(f"{username} already has a key. Use New key on its row to replace it.")
                action = "issue-uploader"
            if action in {"issue-uploader", "revoke-uploader"}:
                token = accounts.deployment(username, revoke=action == "revoke-uploader")
                if not token:
                    return team_page({"stopped": username})
                return team_page({"settings": connection_settings(origin, token)})
            if action == "remove":
                accounts.remove(username)
                return RedirectResponse("/settings/team", 303)
            if action in {"invite", "reset"}:
                code = accounts.link(action, username)
                return team_page({
                    "name": username, "link": f"{origin}/auth/{action}?code={code}",
                    "expires": "24 hours" if action == "invite" else "30 minutes",
                })
        except AccountError as error:
            return team_page({"error": str(error)}, 400)
        raise HTTPException(400)

    first_deployment = "my-agent"

    def connect_page(settings=None):
        return _page("connect.html", "Connect your first agent", script="/js/connect.js", eyebrow="Get started",
                     signed_in=True, settings=settings, agent=first_deployment,
                     has_key=first_deployment in accounts.deployments())

    @app.get("/settings/connect")
    def connect():
        return connect_page()

    @app.post("/settings/connect", max_body_size=1024)
    def create_connection(action: _TEXT):
        if action not in {"create", "replace"}:
            raise HTTPException(400)
        # "Create" never replaces: a second click or a resubmitted form must not
        # revoke a credential already pasted into a worker.
        if action == "create" and first_deployment in accounts.deployments():
            return connect_page()
        return connect_page(connection_settings(origin, accounts.deployment(first_deployment)))

    # Each rendered form has its own ID, so refreshing the page that shows a new
    # key can't quietly create another one. The secret itself is never kept.
    used_forms: dict[tuple[str, str], float] = {}
    used_forms_lock = Lock()

    def claim_form(owner: str, form_id: str) -> bool:
        with used_forms_lock:
            now = time.monotonic()
            if len(used_forms) > 10_000:
                for key in [key for key, seen in used_forms.items() if now - seen > 86_400]:
                    del used_forms[key]
            if (owner, form_id) in used_forms:
                return False
            used_forms[(owner, form_id)] = now
            return True

    def release_form(owner: str, form_id: str) -> None:
        with used_forms_lock:
            used_forms.pop((owner, form_id), None)

    def assistants_page(owner, *, issued=None, error="", status=200):
        return _page(
            "assistants.html", "Connect an assistant", eyebrow="Settings", signed_in=True,
            script="/js/connect.js", keys=accounts.assistant_keys(owner), clients=_ASSISTANT_CLIENTS,
            issued=issued, error=error, status=status, now=int(time.time()), relative_time=_relative_time,
            form_id=secrets.token_hex(16),
        )

    @app.get(_ASSISTANTS)
    def assistants(request: Request):
        return assistants_page(request.state.identity.name)

    @app.get(_ASSISTANT_STATUS)
    def assistant_key_status(request: Request, key_id: Annotated[str, Query(pattern=r"^[a-f0-9]{32}$")]):
        for key in accounts.assistant_keys(request.state.identity.name):
            if key.id == key_id:
                return {"last_used": key.last_used}
        raise HTTPException(404, "Key is no longer available.")

    @app.post(_ASSISTANTS, max_body_size=4096)
    def change_assistant_key(
        request: Request, action: _TEXT, name: _TEXT = "", access: _TEXT = "", client: _TEXT = "", key_id: _TEXT = "",
        form_id: _TEXT = "",
    ):
        owner = request.state.identity.name
        if action == "revoke":
            revoked = accounts.revoke_assistant_key(owner, key_id)
            if revoked is None:
                raise HTTPException(404, "Key is no longer available.")
            request.state.changed_key = (key_id, revoked)
            return RedirectResponse(_ASSISTANTS, 303)
        purpose = _ASSISTANT_ACCESS.get(access)
        if action != "create" or purpose is None or client not in _ASSISTANT_CLIENTS:
            raise HTTPException(422, "Choose an access level and a client.")
        if not re.fullmatch(r"[a-f0-9]{32}", form_id):
            raise HTTPException(422, "Reload the page and create the key again.")
        if not claim_form(owner, form_id):
            return assistants_page(owner, status=409, error=(
                "This form already created a key, and a key is shown only once. "
                "If you didn't save it, revoke it below and create a new one."
            ))
        try:
            key_id, token = accounts.issue_assistant_key(
                owner, name, purpose, browser_token=request.cookies.get(cookie_name, ""),
            )
        except AccountError as error:
            release_form(owner, form_id)
            return assistants_page(owner, error=str(error), status=400)
        request.state.changed_key = (key_id, name.strip())
        setup = _assistant_setup(client, origin, token)
        return assistants_page(owner, issued={
            **setup, "id": key_id, "client": _ASSISTANT_CLIENTS[client], "script": client == "script",
        })
