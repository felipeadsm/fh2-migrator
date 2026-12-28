"""Cliente HTTP FH2: envelope {code,message,data}, retry, sem redirects, sem vazar segredos."""
from __future__ import annotations

import asyncio
import logging
import re
from typing import Any

import httpx

from .errors import ApiError
from .redact import scrub

log = logging.getLogger("fh2mig.http")
_RETRY_STATUS = {429, 500, 502, 503, 504}
_RETRY_MSG = re.compile(r"server error|try again|busy|timeout", re.I)


class FH2Http:
    def __init__(self, root: str, token: str, *, auth: str = "x-user-token", verify: bool = True,
                 timeout: float = 60.0, retries: int = 4, backoff: float = 1.0,
                 transport: httpx.AsyncBaseTransport | None = None, name: str = "fh2"):
        self.root = root.rstrip("/")
        self._token = token
        self._auth = auth
        self.name = name
        self._retries = retries
        self._backoff = backoff
        self.client = httpx.AsyncClient(
            verify=verify, timeout=timeout, follow_redirects=False, transport=transport,
            limits=httpx.Limits(max_connections=64, max_keepalive_connections=32, keepalive_expiry=5.0),
        )

    def headers(self, project: str | None) -> dict[str, str]:
        h = {"Accept": "application/json"}
        if self._auth in ("x-user-token", "both"):
            h["x-user-token"] = self._token
        if self._auth in ("bearer", "both"):
            h["Authorization"] = f"Bearer {self._token}"
        if project:
            h["X-Project-Uuid"] = project
        return h

    def _err(self, msg: str, **kw: Any) -> ApiError:
        return ApiError(scrub(msg, (self._token,)), **kw)

    async def _send(self, method: str, path: str, project: str | None, params: dict | None,
                    json: Any) -> httpx.Response:
        import uuid

        url = f"{self.root}{path}"
        last: Exception | None = None
        for attempt in range(self._retries + 1):
            hdrs = {**self.headers(project), "X-Request-Id": str(uuid.uuid4())}
            try:
                resp = await self.client.request(method, url, headers=hdrs, params=params, json=json)
                if resp.status_code in _RETRY_STATUS and attempt < self._retries:
                    last = self._err(f"HTTP {resp.status_code}", status=resp.status_code, path=path, retryable=True)
                else:
                    return resp
            except httpx.TransportError as exc:
                last = self._err(f"{type(exc).__name__}: {exc}", path=path, retryable=True)
            if attempt < self._retries:
                await asyncio.sleep(min(30.0, self._backoff * (2 ** attempt)))
        assert last is not None
        raise last

    async def request(self, method: str, path: str, *, project: str | None = None,
                      params: dict | None = None, json: Any = None, envelope: bool = True) -> Any:
        for attempt in range(self._retries + 1):
            resp = await self._send(method, path, project, params, json)
            if resp.status_code >= 400:
                raise self._err(f"{self.name}: HTTP {resp.status_code} em {method} {path}: {resp.text[:300]}",
                                status=resp.status_code, path=path)
            try:
                body = resp.json()
            except ValueError:
                if envelope:
                    raise self._err(f"{self.name}: resposta não-JSON em {method} {path}", status=resp.status_code, path=path)
                return resp.content
            if not envelope or not isinstance(body, dict) or "code" not in body:
                return body
            if body["code"] in (0, "0"):
                return body.get("data")
            msg = str(body.get("message") or "")
            retryable = bool(_RETRY_MSG.search(msg))
            if retryable and attempt < self._retries:
                await asyncio.sleep(min(30.0, self._backoff * (2 ** attempt)))
                continue
            raise self._err(f"{self.name}: code={body['code']} em {method} {path}: {msg}",
                            status=resp.status_code, code=body["code"], path=path, retryable=retryable)
        raise self._err(f"{self.name}: esgotou tentativas em {method} {path}", path=path)

    async def get(self, path: str, **kw: Any) -> Any:
        return await self.request("GET", path, **kw)

    async def post(self, path: str, **kw: Any) -> Any:
        return await self.request("POST", path, **kw)

    async def put(self, path: str, **kw: Any) -> Any:
        return await self.request("PUT", path, **kw)

    async def redirect_location(self, path: str, *, project: str | None = None, params: dict | None = None) -> str:
        """Para rotas do OP que respondem 302 direto para a URL assinada."""
        resp = await self._send("GET", path, project, params, None)
        if resp.status_code in (301, 302, 303, 307, 308):
            loc = resp.headers.get("Location")
            if loc:
                return loc
        if resp.status_code == 200:
            try:
                data = resp.json().get("data") or {}
                if data.get("url"):
                    return data["url"]
            except ValueError:
                pass
        raise self._err(f"{self.name}: sem URL de download em GET {path} (HTTP {resp.status_code})",
                        status=resp.status_code, path=path)

    async def aclose(self) -> None:
        await self.client.aclose()
