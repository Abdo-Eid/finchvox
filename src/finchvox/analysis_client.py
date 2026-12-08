"""HTTP client shared by the local CLI and MCP tools."""

from ipaddress import ip_address
from urllib.parse import quote, urlsplit

import aiohttp

from finchvox.analysis_types import API_PREFIX
from finchvox.session import SAFE_SESSION_ID

DEFAULT_ANALYSIS_URL = "http://127.0.0.1:3000"


class AnalysisClientError(Exception):
    def __init__(self, status: int | None, detail: object):
        self.status = status
        self.detail = detail
        super().__init__(str(detail))

    def to_dict(self) -> dict:
        return {"status": self.status, "detail": self.detail}


def _loopback(host: str | None) -> bool:
    if host == "localhost":
        return True
    try:
        return ip_address(host or "").is_loopback
    except ValueError:
        return False


class AnalysisClient:
    def __init__(self, url: str):
        parts = urlsplit(url)
        if (
            parts.scheme not in ("http", "https") or not _loopback(parts.hostname)
            or parts.path not in ("", "/") or parts.query or parts.fragment or parts.username is not None
        ):
            raise ValueError("Use a loopback Finchvox origin, such as http://127.0.0.1:3000.")
        self._url = url.rstrip("/") + API_PREFIX

    async def _request(self, path: str, *, body=None, params=None) -> dict:
        method = "GET" if body is None else "POST"
        status = None
        try:
            async with (
                aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=15)) as http,
                http.request(
                    method, self._url + path, json=body, params=params, allow_redirects=False,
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

    async def get_catalog(self) -> dict:
        return await self._request("/catalog")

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
