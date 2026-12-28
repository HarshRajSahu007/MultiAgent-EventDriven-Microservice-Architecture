"""Calls from one service to another, always with a fresh call token.

The token is made for exactly one receiving service, so a token stolen from a request to
the guardrails cannot be replayed against the orders agent. When the call is part of a
task, the gateway's task token goes along unchanged.
"""

import logging
from contextlib import asynccontextmanager

import httpx

from common.identity import GRANT_HEADER, TASK_HEADER, Identity, TaskContext
from common.telemetry import log, request_id
from common.web import ApiError


class ServiceClient:
    def __init__(self, identity: Identity, *, service: str, url: str, timeout: float = 10):
        self.identity, self.service = identity, service
        self.http = httpx.AsyncClient(
            base_url=url,
            timeout=httpx.Timeout(timeout, connect=3),
            # The default of 100 connections would quietly cap a busy pod.
            limits=httpx.Limits(max_connections=1000, max_keepalive_connections=100),
            # Internal traffic must not wander off through a corporate web proxy.
            trust_env=False,
        )

    def headers(
        self,
        *,
        task: TaskContext | None = None,
        user: str | None = None,
        grant: str | None = None,
    ) -> dict[str, str]:
        user = task.user if task else user
        token = self.identity.call_token(self.service, user, task.task if task else None)
        headers = {"Authorization": f"Bearer {token}", "X-Request-ID": request_id.get()}
        if task:
            headers[TASK_HEADER] = task.token
        if grant:
            headers[GRANT_HEADER] = grant
        return headers

    async def call(self, method: str, path: str, *, json=None, **who) -> httpx.Response:
        try:
            response = await self.http.request(method, path, json=json, headers=self.headers(**who))
        except httpx.HTTPError as exc:
            raise self._unavailable() from exc
        self._raise_for(response)
        return response

    @asynccontextmanager
    async def stream(self, method: str, path: str, *, json=None, **who):
        try:
            async with self.http.stream(method, path, json=json, headers=self.headers(**who)) as r:
                if r.is_error:
                    await r.aread()
                self._raise_for(r)
                yield r
        except httpx.HTTPError as exc:
            raise self._unavailable() from exc

    def _unavailable(self) -> ApiError:
        return ApiError(503, "unavailable", f"{self.service} is not reachable", retry_after=5)

    def _raise_for(self, response: httpx.Response) -> None:
        """Our own error format is passed on as it is; those messages are written for people."""
        if not response.is_error:
            return
        try:
            error = response.json()["error"]
        except (ValueError, KeyError) as exc:
            raise self._unavailable() from exc
        if error["code"] in ("not_allowed", "no_task", "task_mismatch"):
            # Our own keys or wiring are wrong. The person cannot fix that.
            log("service_auth_failed", level=logging.ERROR, target=self.service, code=error["code"])
            raise self._unavailable()
        retry = response.headers.get("retry-after")
        raise ApiError(
            response.status_code, error["code"], error["message"], float(retry) if retry else None
        )

    async def close(self) -> None:
        await self.http.aclose()
