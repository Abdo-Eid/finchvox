"""Browser sign-in and per-origin storage for the bundled timing client."""

import asyncio
import secrets
import socket
import time
import webbrowser
from http.server import BaseHTTPRequestHandler, HTTPServer
from urllib.parse import parse_qs, urlencode, urlsplit

from finchvox.analysis_client import AnalysisClient, AnalysisClientError
from finchvox.shared_accounts import proof_challenge

# The OS credential store is only needed by `finchvox login` and `logout`, so it
# ships in the `cli` extra and stays out of the server and its container image.
try:
    import keyring
    from keyring.errors import KeyringError
except ImportError:
    keyring = None

    class KeyringError(Exception):
        """Never raised: stands in for keyring's error when keyring is absent."""

_SERVICE = "Finchvox timing access"
_INSTALL_HINT = 'Saving a sign-in needs the CLI extra: install "finchvox[cli]".'


def saved_token(origin: str) -> str | None:
    """The saved timing credential, or None (also when the CLI extra is absent)."""
    if keyring is None:
        return None
    try:
        return keyring.get_password(_SERVICE, origin)
    except (KeyringError, RuntimeError) as error:
        raise ValueError("OS credential store unavailable; use FINCHVOX_TIMING_TOKEN for scripts.") from error


def login(client: AnalysisClient) -> None:
    if keyring is None:
        raise ValueError(_INSTALL_HINT)
    state, verifier = secrets.token_urlsafe(32), secrets.token_urlsafe(32)
    code = None

    class Callback(BaseHTTPRequestHandler):
        def setup(self):
            self.request.settimeout(3)
            super().setup()

        def log_message(self, format, *args):
            pass

        def do_GET(self):
            nonlocal code
            url = urlsplit(self.path)
            query = parse_qs(url.query)
            expected_host = f"127.0.0.1:{self.server.server_port}"
            if (self.headers.get("Host") != expected_host or url.path != "/callback"
                    or query.get("state") != [state] or len(query.get("code", [])) != 1):
                self.send_error(400)
                return
            code = query["code"][0]
            self.send_response(200)
            self.send_header("Content-Type", "text/plain; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(b"Return to Finchvox in your terminal.")

    class CallbackServer(HTTPServer):
        allow_reuse_address = False
        timeout = 1

        def server_bind(self):
            if hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
                self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
            super().server_bind()

    with CallbackServer(("127.0.0.1", 0), Callback) as server:
        query = urlencode({"port": server.server_port, "state": state, "challenge": proof_challenge(verifier)})
        if not webbrowser.open(f"{client.origin}/auth/cli?{query}"):
            raise ValueError("Could not open a browser for sign-in.")
        deadline = time.monotonic() + 180
        while code is None and time.monotonic() < deadline:
            server.handle_request()
    if code is None:
        raise ValueError("Browser sign-in timed out.")
    previous = saved_token(client.origin)
    token = asyncio.run(client.exchange_cli_code(code, verifier))
    try:
        keyring.set_password(_SERVICE, client.origin, token)
        if saved_token(client.origin) != token:
            raise KeyringError("Credential was not stored")
    except (KeyringError, RuntimeError, ValueError) as error:
        _revoke(AnalysisClient(client.origin, token=token, ca_file=client.ca_file))
        raise ValueError("Could not save the session in the OS credential store.") from error
    if previous:
        _revoke(AnalysisClient(client.origin, token=previous, ca_file=client.ca_file))


def _revoke(client: AnalysisClient) -> None:
    try:
        asyncio.run(client.revoke_cli_token())
    except AnalysisClientError as error:
        if error.status != 401:
            raise


def logout(origin: str, ca_file: str | None) -> None:
    if keyring is None:
        raise ValueError(_INSTALL_HINT)
    token = saved_token(origin)
    if token:
        _revoke(AnalysisClient(origin, token=token, ca_file=ca_file))
        try:
            keyring.delete_password(_SERVICE, origin)
        except KeyringError as error:
            raise ValueError("The server revoked this session, but the OS credential store could not remove it.") from error
