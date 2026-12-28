"""Who is calling, on whose behalf, and with whose permission.

With several agents, "the request came from inside the cluster" proves nothing. An agent
that read a poisoned web page, or a pod that was broken into, sits inside the cluster too.
So every hop carries signed tokens, and every service checks them itself.

All tokens are short JWTs signed with Ed25519. Each service has its own private key, and
knows the public keys of the others (the "trust bundle"). A service can prove who it is,
but it cannot sign as anyone else: the key that signs as the orders agent exists only in
the orders agent.

Four kinds of token, each with its own "typ", so that one can never be passed off as another:

  call      Every internal request. "I am the orchestrator; this is for the orders agent;
            it is about user U and task T." Signed by the caller, valid for 60 seconds.
            Each endpoint has a list of the callers it accepts.

  task      One per task. "User U, who is logged in, started task T in conversation C,
            and may use these scopes." Signed by the gateway, the only service that sees
            the user's login. It travels with the task through every agent and tool. A tool
            that touches someone's data takes the user from this token, never from the
            model's arguments and never from the agent that called it.

  proposal  Signed by the tool that would act, such as orders-tools. It names the exact
            action, its arguments, and the sentence the person will be shown. Code writes
            that sentence, not the model, so the model cannot describe one thing and do another.

  grant     Signed by the gateway once the person said yes to one proposal in the app.
            The tool acts only with a grant for exactly the proposal it signed.

A service mesh with mTLS (or SPIFFE identities) could replace call tokens. The task token
and the grant would still be needed: mTLS tells you which pod is calling, not for whom,
and not whether a person agreed.
"""

import base64
import hashlib
import json
import os
import time
import uuid
from dataclasses import dataclass
from pathlib import Path

import jwt
from cryptography.hazmat.primitives.asymmetric.ed25519 import (
    Ed25519PrivateKey,
    Ed25519PublicKey,
)
from fastapi import Request

from common.config import ConfigError, env, secret
from common.web import ApiError

CALL_SECONDS = 60
TASK_SECONDS = 15 * 60
PROPOSAL_SECONDS = 15 * 60
GRANT_SECONDS = 5 * 60
LEEWAY = 5  # seconds of clock difference between pods that we accept

TASK_AUDIENCE = "support-platform"  # every internal service accepts task tokens
TASK_HEADER, GRANT_HEADER = "X-Task-Token", "X-Approval-Grant"


def canonical(value) -> bytes:
    """The same JSON for the same data, whatever order the keys came in."""
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode()


def proposal_id(user: str, task: str, action: str, args: dict) -> str:
    """Names one exact action. Change the order number or any other argument, and it is a
    different proposal that nobody has approved."""
    return hashlib.sha256(canonical([user, task, action, args])).hexdigest()[:32]


@dataclass(frozen=True)
class Caller:
    """A verified call token."""

    service: str
    user: str | None
    task: str | None


@dataclass(frozen=True)
class TaskContext:
    """A verified task token, plus the token itself, to hand on to the next hop."""

    user: str
    task: str
    conversation: str
    scopes: frozenset[str]
    tier: str
    token: str

    def require(self, scope: str) -> None:
        if scope not in self.scopes:
            raise ApiError(403, "scope_missing", f"This task may not use {scope}")


class Identity:
    """This service's own key, and the public keys of all the others."""

    def __init__(self, name: str, private_key: Ed25519PrivateKey, bundle: dict[str, str]):
        self.name = name
        self._key = private_key
        self.public_keys: dict[str, Ed25519PublicKey] = {
            service: Ed25519PublicKey.from_public_bytes(base64.b64decode(key))
            for service, key in bundle.items()
        }
        mine = private_key.public_key().public_bytes_raw()
        if self.public_keys.get(name) and self.public_keys[name].public_bytes_raw() != mine:
            raise ConfigError(f"The trust bundle has a different public key for {name}")

    @classmethod
    def from_environment(cls) -> "Identity":
        raw = base64.b64decode(secret("SERVICE_PRIVATE_KEY", min_length=40))
        return cls(env("SERVICE_NAME"), Ed25519PrivateKey.from_private_bytes(raw), load_bundle())

    # --- Signing ---------------------------------------------------------------------

    def sign(self, typ: str, audience: str, seconds: int, **claims) -> str:
        now = int(time.time())
        payload = {
            "iss": self.name,
            "aud": audience,
            "iat": now,
            "exp": now + seconds,
            "jti": uuid.uuid4().hex,
            **{k: v for k, v in claims.items() if v is not None},
        }
        return jwt.encode(payload, self._key, "EdDSA", headers={"kid": self.name, "typ": typ})

    def call_token(self, audience: str, user: str | None = None, task: str | None = None) -> str:
        return self.sign("call+jwt", audience, CALL_SECONDS, sub=user, task=task)

    def card_signer(self):
        """Signs this agent's A2A agent card, so callers can check it really is us."""
        from a2a.utils.signing import create_agent_card_signer

        return create_agent_card_signer(self._key, {"kid": self.name, "alg": "EdDSA"})

    # --- Checking --------------------------------------------------------------------

    def verify(self, token: str, *, typ: str, audience: str, issuers: set[str]) -> dict:
        """Checks the signature, the type, who signed it, who it is for, and the time.

        The key is chosen by the claimed issuer, and only from our own bundle. A token can
        never bring its own key, nor pick its own algorithm.
        """
        try:
            header = jwt.get_unverified_header(token)
            issuer = header.get("kid")
            if issuer not in issuers or issuer not in self.public_keys:
                raise jwt.InvalidIssuerError("not a trusted signer here")
            found = jwt.decode_complete(
                token,
                self.public_keys[issuer],
                algorithms=["EdDSA"],
                audience=audience,
                issuer=issuer,
                leeway=LEEWAY,
                options={"require": ["exp", "iat", "iss", "aud"]},
            )
        except (jwt.PyJWTError, ValueError) as exc:
            raise TokenError(str(exc)) from exc
        if found["header"].get("typ") != typ:
            raise TokenError(f"expected a {typ}")
        return found["payload"]


class TokenError(Exception):
    pass


def load_bundle() -> dict[str, str]:
    """Public keys by service name. Not secret: a ConfigMap in Kubernetes."""
    path = Path(env("TRUST_BUNDLE_FILE", "/etc/trust/bundle.json"))
    if path.exists():
        return json.loads(path.read_text())
    if raw := os.environ.get("TRUST_BUNDLE"):
        return json.loads(raw)
    raise ConfigError("No trust bundle. Run: python scripts/make_env.py")


# --- FastAPI dependencies --------------------------------------------------------------


class RequireCaller:
    """Lets in only the named services. Returns who called."""

    def __init__(self, identity: Identity, *callers: str):
        self.identity, self.callers = identity, set(callers)

    async def __call__(self, request: Request) -> Caller:
        return caller_from_headers(self.identity, request.headers, self.callers)


def caller_from_headers(identity: Identity, headers, callers: set[str]) -> Caller:
    scheme, _, token = headers.get("authorization", "").partition(" ")
    try:
        claims = identity.verify(
            token if scheme == "Bearer" else "",
            typ="call+jwt",
            audience=identity.name,
            issuers=callers,
        )
    except TokenError as exc:
        raise ApiError(
            401, "not_allowed", "A valid call token from an allowed service is required"
        ) from exc
    return Caller(claims["iss"], claims.get("sub"), claims.get("task"))


class RequireTask:
    """Requires a task token from the gateway, for the same user and task as the call."""

    def __init__(self, identity: Identity, *callers: str, scope: str | None = None):
        self.caller = RequireCaller(identity, *callers)
        self.identity, self.scope = identity, scope

    async def __call__(self, request: Request) -> TaskContext:
        caller = await self.caller(request)
        task = task_from_headers(self.identity, request.headers, caller)
        if self.scope:
            task.require(self.scope)
        return task


def task_from_headers(identity: Identity, headers, caller: Caller) -> TaskContext:
    task = task_from_token(identity, headers.get(TASK_HEADER.lower(), ""))
    # The caller says "this is for user U, task T". The gateway's token must agree, or
    # an agent could pair one person's task token with a request about someone else.
    if (caller.user, caller.task) != (task.user, task.task):
        raise ApiError(403, "task_mismatch", "The call and the task token do not match")
    return task


def task_from_token(identity: Identity, token: str) -> TaskContext:
    try:
        claims = identity.verify(token, typ="task+jwt", audience=TASK_AUDIENCE, issuers={"gateway"})
    except TokenError as exc:
        raise ApiError(401, "no_task", "A valid task token is required") from exc
    return TaskContext(
        user=claims["sub"],
        task=claims["task"],
        conversation=claims["conv"],
        scopes=frozenset(claims.get("scope", "").split()),
        tier=claims.get("tier", "free"),
        token=token,
    )
