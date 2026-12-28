"""Gateway: the only service the internet can reach.

Every request passes the same checks, cheapest first, so hostile traffic is dropped before
it costs anything:

    size limit -> valid login token -> rate limit -> forward

Two things only the gateway can do, because only the gateway sees the person's login:
  - It starts each task with a *task token*: who the person is, which task, which
    conversation, and what the agents may do for them. Every agent and tool down the line
    checks it. (See common/identity.py.)
  - It turns a person's "yes" into an *approval grant* for exactly one proposal, after
    checking that the proposal was signed by the tool that would act, and is about this
    person and this task.

The gateway holds no password and no AI provider key, and runs no agent.
"""

import asyncio
import time
import uuid
from contextlib import asynccontextmanager
from uuid import UUID

import httpx
import jwt
import redis.asyncio as redis
from fastapi import Depends, Header, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse, Response
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from pydantic import BaseModel, ConfigDict, Field

from common.clients import ServiceClient
from common.config import env, secret
from common.identity import (
    GRANT_SECONDS,
    TASK_AUDIENCE,
    TASK_SECONDS,
    Identity,
    TaskContext,
    TokenError,
)
from common.ratelimit import RateLimiter
from common.telemetry import open_streams
from common.web import ApiError, ClosingStream, create_app

# New questions per minute and burst, by plan. A question costs several model calls.
TASK_LIMITS = {"free": (10, 5), "pro": (30, 10)}
READ_LIMIT = (240, 60)  # status, events, history: cheap
# Per address, for people who are not logged in. Generous: an office can share one.
LOGIN_LIMIT = (60, 30)
SESSION_LIMIT = (600, 200)
TRUSTED_PROXIES = int(env("TRUSTED_PROXIES", "0"))
MAX_STREAMS = int(env("MAX_STREAMS", "2000"))
# What agents may do for a logged-in customer. A plan or a risk score could narrow this.
SCOPES = "kb:read orders:read orders:refund"

identity = Identity.from_environment()


class Person:
    def __init__(self, id: str, tier: str):
        self.id, self.tier = id, tier


class TokenVerifier:
    """Checks login tokens with the auth service's public keys, which it caches."""

    def __init__(self, jwks_url: str):
        self.url, self.keys, self.fetched_at = jwks_url, {}, 0.0
        self.lock = asyncio.Lock()

    async def verify(self, token: str) -> Person:
        try:
            key_id = jwt.get_unverified_header(token).get("kid")
            claims = jwt.decode(
                token,
                await self._key(key_id),
                # Fixed here, never read from the token: otherwise an attacker could ask
                # for "none", or for an algorithm that misuses the public key.
                algorithms=["EdDSA"],
                audience="llm-api",
                issuer="auth",
                options={"require": ["exp", "iat", "sub", "aud", "iss"]},
            )
            return Person(str(UUID(claims["sub"])), claims.get("tier", "free"))
        except (jwt.PyJWTError, ValueError) as exc:
            raise ApiError(401, "bad_token", "Your session is not valid. Log in again.") from exc

    async def _key(self, key_id):
        if key_id not in self.keys:
            async with self.lock:
                # An unknown key ID may mean the keys were rotated, or that someone makes
                # IDs up. Fetch again, but at most once every ten seconds.
                if key_id not in self.keys and time.monotonic() - self.fetched_at > 10:
                    await self._fetch()
        if key_id not in self.keys:
            raise jwt.InvalidKeyError("unknown key ID")
        return self.keys[key_id]

    async def _fetch(self) -> None:
        self.fetched_at = time.monotonic()
        try:
            async with httpx.AsyncClient(timeout=3, trust_env=False) as http:
                found = (await http.get(self.url)).raise_for_status().json()["keys"]
        except httpx.HTTPError as exc:
            self.fetched_at = 0.0
            raise ApiError(503, "unavailable", "Cannot check logins right now", 5) from exc
        self.keys = {k["kid"]: jwt.PyJWK.from_dict(k, algorithm="EdDSA") for k in found}


@asynccontextmanager
async def lifespan(app):
    app.state.redis = redis.from_url(secret("REDIS_URL", min_length=8), socket_timeout=1)
    app.state.limiter = RateLimiter(app.state.redis)
    app.state.tokens = TokenVerifier(env("AUTH_URL") + "/.well-known/jwks.json")
    app.state.auth = ServiceClient(identity, service="auth", url=env("AUTH_URL"))
    app.state.lead = ServiceClient(
        identity, service="orchestrator", url=env("ORCHESTRATOR_URL"), timeout=30
    )
    yield
    await app.state.auth.close()
    await app.state.lead.close()
    await app.state.redis.aclose()


app = create_app("gateway", lifespan=lifespan, max_body=16 * 1024, public=True)
if origins := env("ALLOWED_ORIGINS", ""):
    app.add_middleware(
        CORSMiddleware,
        allow_origins=origins.split(","),  # an explicit list, never "*"
        allow_methods=["GET", "POST", "DELETE"],
        allow_headers=["Authorization", "Content-Type", "Last-Event-ID"],
    )


def client_address(request: Request) -> str:
    """Count X-Forwarded-For from the right: only the last entries come from our own
    proxies. Reading the first entry is the classic way to get this wrong."""
    hops = [h.strip() for h in request.headers.get("x-forwarded-for", "").split(",") if h.strip()]
    if TRUSTED_PROXIES and len(hops) >= TRUSTED_PROXIES:
        return hops[-TRUSTED_PROXIES]
    return request.client.host


def limit_by_address(kind: str, limit: tuple[int, int]):
    async def check(request: Request) -> None:
        await app.state.limiter.check(f"{kind}:{client_address(request)}", *limit)

    return Depends(check)


async def person(
    credentials: HTTPAuthorizationCredentials | None = Depends(HTTPBearer(auto_error=False)),
) -> Person:
    if credentials is None:
        raise ApiError(401, "no_token", "Log in and send your access token")
    return await app.state.tokens.verify(credentials.credentials)


async def reader(who: Person = Depends(person)) -> Person:
    await app.state.limiter.check(f"read:{who.id}", *READ_LIMIT)
    return who


def task_token(who: Person, task: str, conversation: str) -> TaskContext:
    token = identity.sign(
        "task+jwt",
        TASK_AUDIENCE,
        TASK_SECONDS,
        sub=who.id,
        task=task,
        conv=conversation,
        scope=SCOPES,
        tier=who.tier,
    )
    return TaskContext(who.id, task, conversation, frozenset(SCOPES.split()), who.tier, token)


class Strict(BaseModel):
    """Unknown fields are refused, so nobody can slip in something like "system"."""

    model_config = ConfigDict(extra="forbid")


class Credentials(Strict):
    email: str = Field(max_length=254, examples=["ada@example.com"])
    password: str = Field(max_length=128, examples=["correct horse battery"])


class RefreshRequest(Strict):
    refresh_token: str = Field(max_length=100)


class TaskRequest(Strict):
    message: str = Field(min_length=1, max_length=4000)
    conversation_id: UUID | None = None


class ApprovalRequest(Strict):
    approve: bool
    proposal: str | None = Field(default=None, max_length=8000)


# --- Login. The only routes that work without a token. ---------------------------------


@app.post(
    "/v1/auth/register", status_code=202, dependencies=[limit_by_address("login", LOGIN_LIMIT)]
)
async def register(body: Credentials):
    return await to_auth("register", body)


@app.post("/v1/auth/login", dependencies=[limit_by_address("login", LOGIN_LIMIT)])
async def login(body: Credentials):
    return await to_auth("login", body)


@app.post("/v1/auth/refresh", dependencies=[limit_by_address("session", SESSION_LIMIT)])
async def refresh(body: RefreshRequest):
    return await to_auth("refresh", body)


@app.post(
    "/v1/auth/logout", status_code=204, dependencies=[limit_by_address("session", SESSION_LIMIT)]
)
async def logout(body: RefreshRequest):
    await app.state.auth.call("POST", "/internal/logout", json=body.model_dump())


async def to_auth(action: str, body: BaseModel):
    answer = await app.state.auth.call("POST", f"/internal/{action}", json=body.model_dump())
    return JSONResponse(answer.json(), answer.status_code)


# --- Tasks -----------------------------------------------------------------------------


@app.post("/v1/tasks", status_code=202)
async def ask(body: TaskRequest, who: Person = Depends(person)):
    """Ask a question. Returns at once with a task ID; follow it at /v1/tasks/{id}/events."""
    await app.state.limiter.check(f"task:{who.id}", *TASK_LIMITS[who.tier])
    conversation = str(body.conversation_id or uuid.uuid4())
    task = task_token(who, str(uuid.uuid4()), conversation)
    reply = await app.state.lead.call(
        "POST", "/internal/tasks", json={"message": body.message}, task=task
    )
    return JSONResponse(reply.json(), reply.status_code)


@app.get("/v1/tasks/{task_id}")
async def status(task_id: UUID, who: Person = Depends(reader)):
    return (await app.state.lead.call("GET", f"/internal/tasks/{task_id}", user=who.id)).json()


@app.get("/v1/tasks/{task_id}/events")
async def follow(
    task_id: UUID,
    who: Person = Depends(reader),
    last_event_id: str | None = Header(default=None, pattern=r"^\d+(-\d+)?$"),
):
    """Server-sent events: working, step, approval_needed, message, done. After a dropped
    connection, browsers send Last-Event-ID and the stream carries on from there."""
    if open_streams.count >= MAX_STREAMS:
        raise ApiError(503, "busy", "We are very busy. Please try again.", retry_after=2)
    path = f"/internal/tasks/{task_id}/events?after={last_event_id or '0'}"
    chunks = relay(path, who)
    first = await anext(chunks)  # errors up to here still get a proper status code
    return ClosingStream(prepend(first, chunks), "text/event-stream")


async def relay(path: str, who: Person):
    with open_streams.track("gateway"):
        async with app.state.lead.stream("GET", path, user=who.id) as response:
            yield ""
            async for chunk in response.aiter_text():
                yield chunk


async def prepend(first: str, chunks):
    try:
        yield first
        async for chunk in chunks:
            yield chunk
    finally:
        await chunks.aclose()


@app.post("/v1/tasks/{task_id}/approval", status_code=202)
async def approve(task_id: UUID, body: ApprovalRequest, who: Person = Depends(reader)):
    """The person's answer to a proposal. A yes becomes a grant for that one proposal."""
    current = (await app.state.lead.call("GET", f"/internal/tasks/{task_id}", user=who.id)).json()
    task = task_token(who, str(task_id), current["conversation_id"])
    grant = None
    if body.approve:
        try:
            proposal = identity.verify(
                body.proposal or "",
                typ="proposal+jwt",
                audience="gateway",
                issuers={"orders-tools"},
            )
        except TokenError as exc:
            raise ApiError(
                400, "bad_proposal", "This proposal is not valid or has expired"
            ) from exc
        if (proposal["sub"], proposal["task"]) != (who.id, str(task_id)):
            raise ApiError(403, "not_yours", "This proposal is not for you or not for this task")
        grant = identity.sign(
            "grant+jwt",
            "orders-tools",
            GRANT_SECONDS,
            sub=who.id,
            task=str(task_id),
            pid=proposal["pid"],
            act=proposal["act"],
            amount_cents=proposal.get("amount_cents"),
        )
    reply = await app.state.lead.call(
        "POST",
        f"/internal/tasks/{task_id}/approval",
        json={"approve": body.approve},
        task=task,
        grant=grant,
    )
    return reply.json()


@app.post("/v1/tasks/{task_id}/cancel", status_code=202)
async def cancel(task_id: UUID, who: Person = Depends(reader)):
    return (
        await app.state.lead.call("POST", f"/internal/tasks/{task_id}/cancel", user=who.id)
    ).json()


@app.get("/v1/conversations")
async def conversations(who: Person = Depends(reader)):
    return (await app.state.lead.call("GET", "/internal/conversations", user=who.id)).json()


@app.get("/v1/conversations/{conversation_id}")
async def conversation(conversation_id: UUID, who: Person = Depends(reader)):
    return (
        await app.state.lead.call("GET", f"/internal/conversations/{conversation_id}", user=who.id)
    ).json()


@app.delete("/v1/conversations/{conversation_id}", status_code=204)
async def forget(conversation_id: UUID, who: Person = Depends(reader)):
    await app.state.lead.call("DELETE", f"/internal/conversations/{conversation_id}", user=who.id)
    return Response(status_code=204)
