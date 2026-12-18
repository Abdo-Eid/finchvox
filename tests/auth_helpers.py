"""Clients for tests that go through Finchvox's sign-in and upload credentials.

Every listener requires an identity: a browser session for the UI, replay and
ZIP routes, and a deployment upload credential for collected data. These
helpers redeem the first-admin setup code, sign in, and attach the credential a
test asks for, so each test can exercise the operation it cares about.
"""

import re

import httpx2
from fastapi.testclient import TestClient

PASSWORD = "test call replay password"
OPERATOR = "operator"


def sign_in(server, client, password=PASSWORD):
    """Complete first-admin setup when needed, then sign the client in."""
    code = server.accounts.setup_code()
    if code is not None:
        response = client.post(
            "/auth/setup",
            data={"username": OPERATOR, "password": password, "code": code},
            follow_redirects=False,
        )
        assert response.status_code == 303, response.text
    response = client.post(
        "/auth/sign-in",
        data={"username": OPERATOR, "password": password},
        follow_redirects=False,
    )
    assert response.status_code == 303, response.text


async def sign_in_async(server, client, password=PASSWORD):
    """The same flow over a real HTTP client, such as httpx2.AsyncClient."""
    code = server.accounts.setup_code()
    if code is not None:
        response = await client.post(
            "/auth/setup",
            data={"username": OPERATOR, "password": password, "code": code},
        )
        assert response.status_code == 303, response.text
    response = await client.post(
        "/auth/sign-in", data={"username": OPERATOR, "password": password},
    )
    assert response.status_code == 303, response.text


def issued(page: str, after: str = "") -> str:
    """The first credential or one-time code shown on an account page.

    ``after`` is the text right before it, such as ``"/auth/invite?code="``
    or ``"FINCHVOX_UPLOAD_TOKEN="``. Every secret Finchvox issues is 43 URL-safe
    characters.
    """
    match = re.search(re.escape(after) + r"([A-Za-z0-9_-]{43})(?![A-Za-z0-9_-])", page)
    assert match, f"No issued value after {after!r}"
    return match[1]


def audio_url(session_path: str) -> str:
    """The recording's address for a session path such as ``/api/sessions/<id>``."""
    return session_path.replace("/api/sessions/", "/api/v1/sessions/", 1) + "/audio"


def upload_token(server, name="test-worker"):
    """The deployment credential a worker uses for traces, logs and recordings."""
    cache = server.__dict__.setdefault("_test_credentials", {})
    key = ("upload", name)
    if key not in cache:
        cache[key] = server.accounts.deployment(name)
    return cache[key]


def upload_headers(server, name="test-worker"):
    return {"Authorization": f"Bearer {upload_token(server, name)}"}


def livekit_url(server, name="test-worker", origin=None):
    """What LIVEKIT_OBSERVABILITY_URL is set to: the credential travels in the path."""
    return f"{origin or server.origin}/ingest/livekit/{upload_token(server, name)}"


def timing_headers(server, name=OPERATOR):
    """The credential a script sends to the timing API."""
    cache = server.__dict__.setdefault("_test_credentials", {})
    key = ("timing", name)
    if key not in cache:
        _, token = server.accounts.issue_assistant_key(name, "Test timing client", "timing_key")
        cache[key] = {"Authorization": f"Bearer {token}"}
    return cache[key]


def _attach(client, server, credential, name):
    client.server = server
    client.upload = upload_headers(server, name)
    client.timing = timing_headers(server)
    if credential is not None:
        client.headers["Authorization"] = (
            client.upload if credential == "upload" else client.timing
        )["Authorization"]
    return client


def client_for(
    server, *, credential="upload", base_url=None, follow_redirects=True,
    raise_server_exceptions=True, name="test-worker",
):
    """A client signed in as the operator, with an Origin and a credential.

    ``credential`` sets the default Authorization header: ``"upload"`` (the
    default), ``"timing"``, or ``None``. A test that needs both uses
    ``client.upload`` or ``client.timing`` on the individual request.
    """
    origin = base_url or server.origin
    client = TestClient(
        server.app, base_url=origin, follow_redirects=follow_redirects,
        raise_server_exceptions=raise_server_exceptions,
    )
    client.headers["Origin"] = origin
    sign_in(server, client)
    return _attach(client, server, credential, name)


def http_client(server, *, base_url=None, credential="upload", name="test-worker", **kwargs):
    """A signed-in httpx2 client for a server that is actually listening.

    Sign-in runs on a separate client and its cookies are copied over, so the
    returned client is unopened and can be used in a ``with`` block.
    """
    origin = base_url or server.origin
    with httpx2.Client(base_url=origin, headers={"Origin": origin}, **kwargs) as setup:
        sign_in(server, setup)
        cookies = httpx2.Cookies(setup.cookies)
    client = httpx2.Client(base_url=origin, headers={"Origin": origin}, cookies=cookies, **kwargs)
    return _attach(client, server, credential, name)


async def async_http_client(
    server, *, base_url=None, credential="upload", name="test-worker", **kwargs,
):
    """The async form of :func:`http_client`."""
    origin = base_url or server.origin
    async with httpx2.AsyncClient(base_url=origin, headers={"Origin": origin}, **kwargs) as setup:
        await sign_in_async(server, setup)
        cookies = httpx2.Cookies(setup.cookies)
    client = httpx2.AsyncClient(base_url=origin, headers={"Origin": origin}, cookies=cookies, **kwargs)
    return _attach(client, server, credential, name)

