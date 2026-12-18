"""HTTP client for the local analysis CLI."""

import ssl
from urllib.parse import quote, urlsplit

import aiohttp

from finchvox.analysis_types import API_PREFIX
from finchvox.config import is_loopback_host
from finchvox.session import SAFE_SESSION_ID

DEFAULT_ANALYSIS_URL = "http://127.0.0.1:3000"


class AnalysisClientError(Exception):
    def __init__(self, status: int | None, detail: object):
        self.status = status
        self.detail = detail
        super().__init__(str(detail))

    def to_dict(self) -> dict:
        return {"status": self.status, "detail": self.detail}


class AnalysisClient:
    def __init__(self, url: str, *, token: str | None = None, ca_file: str | None = None):
        parts = urlsplit(url)
        if (
            parts.scheme not in ("http", "https") or not parts.hostname
            or (parts.scheme == "http" and not is_loopback_host(parts.hostname))
            or parts.path not in ("", "/") or parts.query or parts.fragment or parts.username is not None
            or any(char.isspace() or char in "\\@?#" for char in url)
        ):
            raise ValueError("Use a Finchvox HTTPS origin, or a loopback HTTP origin.")
        self.origin = url.rstrip("/")
        self.ca_file = ca_file
        self._headers = {"Authorization": f"Bearer {token}"} if token is not None else {}
        self._ssl = ssl.create_default_context(cafile=ca_file) if ca_file else True

    async def _request(self, path: str, *, body=None, params=None, prefix=API_PREFIX) -> dict:
        method = "GET" if body is None else "POST"
        status = None
        try:
            async with (
                aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=15)) as http,
                http.request(
                    method, self.origin + prefix + path, json=body, params=params, allow_redirects=False,
                    headers=self._headers, ssl=self._ssl,
                ) as response,
            ):
                status = response.status
                reason = response.reason
                payload = await response.json()
        except (aiohttp.ClientError, TimeoutError, ValueError) as error:
            raise AnalysisClientError(status, "No JSON response from the Finchvox analysis API.") from error
        if not isinstance(payload, dict):
            raise AnalysisClientError(status, "Unexpected response from the Finchvox analysis API.")
        if status != 200:
            raise AnalysisClientError(status, payload.get("detail", reason))
        return payload

    @staticmethod
    def _session_path(session_id: str) -> str:
        if not isinstance(session_id, str) or not SAFE_SESSION_ID.fullmatch(session_id):
            raise AnalysisClientError(422, "Invalid session ID.")
        return f"/sessions/{session_id}"

    async def get_catalog(self, dataset: str | None = None) -> dict:
        return await self._request("/catalog", params={"dataset": dataset} if dataset is not None else None)

    async def query(self, body: dict) -> dict:
        return await self._request("/query", body=body)

    async def list_spans(self, session_id: str, limit: int = 50, cursor: str | None = None) -> dict:
        params = {"limit": str(limit)}
        if cursor is not None:
            params["cursor"] = cursor
        return await self._request(f"{self._session_path(session_id)}/spans", params=params)

    async def get_span(self, session_id: str, span_id: str) -> dict:
        if not isinstance(span_id, str) or not span_id or span_id in (".", "..") or "/" in span_id:
            raise AnalysisClientError(422, "Invalid span ID.")
        return await self._request(f"{self._session_path(session_id)}/spans/{quote(span_id, safe='')}")

    async def exchange_cli_code(self, code: str, verifier: str) -> str:
        payload = await self._request("/auth/cli/exchange", body={"code": code, "verifier": verifier}, prefix="")
        return payload["token"]

    async def revoke_cli_token(self) -> None:
        await self._request("/auth/cli/logout", body={}, prefix="")
