"""Auth service: the only place that sees passwords or holds the signing key.

It hands out two tokens. The access token is a signed JWT that lives for ten
minutes; every other service can check it without calling here. The refresh token
is a random string that lives for 30 days and is swapped for a new one each time
it is used.
"""

import asyncio
import hashlib
import secrets
from contextlib import asynccontextmanager
from uuid import uuid4

import asyncpg
import redis.asyncio as redis
from argon2 import PasswordHasher
from argon2.exceptions import VerificationError
from fastapi import Depends
from pydantic import BaseModel, Field, field_validator

from common.config import secret
from common.identity import Identity, RequireCaller
from common.ratelimit import RateLimiter
from common.web import ApiError, create_app
from services.auth.keys import ACCESS_SECONDS, access_token, published

REFRESH_DAYS = 30

# Argon2id with OWASP's baseline settings. Each hash uses 19 MiB for a moment, on
# purpose: it makes guessing billions of passwords on graphics cards expensive.
hasher = PasswordHasher(time_cost=2, memory_cost=19_456, parallelism=1)
# That memory is also why hashing is capped. Without this, a login rush (or an
# attacker) could use up the pod's memory.
hash_slots = asyncio.Semaphore(8)
# Checked when the email is unknown, so "no such user" takes as long as "wrong password".
DECOY_HASH = hasher.hash(secrets.token_hex(16))


@asynccontextmanager
async def lifespan(app):
    app.state.db = await asyncpg.create_pool(secret("DATABASE_URL"), min_size=1, max_size=10)
    app.state.redis = redis.from_url(secret("REDIS_URL", min_length=8))
    app.state.limiter = RateLimiter(app.state.redis)
    yield
    await app.state.db.close()
    await app.state.redis.aclose()


async def ready():
    await app.state.db.fetchval("SELECT 1")


app = create_app("auth", lifespan=lifespan, ready=ready, max_body=4096)
identity = Identity.from_environment()
from_gateway = Depends(RequireCaller(identity, "gateway"))


class Credentials(BaseModel):
    email: str = Field(max_length=254, pattern=r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
    # A length limit at both ends: hashing a 10 MB "password" would be a cheap attack.
    password: str = Field(min_length=12, max_length=128)

    @field_validator("email")
    @classmethod
    def lowercase(cls, value: str) -> str:
        return value.lower()


class RefreshRequest(BaseModel):
    refresh_token: str = Field(min_length=20, max_length=100)


@app.get("/.well-known/jwks.json")
async def public_keys():
    """Public keys only, so this needs no login."""
    return {"keys": published}


@app.post("/internal/register", status_code=202, dependencies=[from_gateway])
async def register(body: Credentials):
    async with hash_slots:
        password_hash = await asyncio.to_thread(hasher.hash, body.password)
    await app.state.db.execute(
        "INSERT INTO auth.users (email, password_hash) VALUES ($1, $2) ON CONFLICT DO NOTHING",
        body.email,
        password_hash,
    )
    # The same answer either way. "That email is taken" tells a stranger who has an account.
    return {"message": "If this email is new, the account is ready. You can log in."}


@app.post("/internal/login", dependencies=[from_gateway])
async def login(body: Credentials):
    # Per account, on top of the gateway's limit per address: an attacker with
    # many addresses still gets only ten guesses per account every 15 minutes.
    account = hashlib.sha256(body.email.encode()).hexdigest()
    await app.state.limiter.check(f"login:{account}", per_minute=10 / 15, burst=10)

    user = await app.state.db.fetchrow(
        "SELECT id, password_hash, tier, disabled FROM auth.users WHERE email = $1", body.email
    )
    stored = user["password_hash"] if user else DECOY_HASH
    async with hash_slots:
        correct = await asyncio.to_thread(password_matches, stored, body.password)
    if not user or not correct or user["disabled"]:
        raise ApiError(401, "bad_credentials", "Email or password is wrong")
    return await issue_tokens(app.state.db, user["id"], user["tier"], family=uuid4())


@app.post("/internal/refresh", dependencies=[from_gateway])
async def refresh(body: RefreshRequest):
    token_hash = hashlib.sha256(body.refresh_token.encode()).digest()
    async with app.state.db.acquire() as conn, conn.transaction():
        # One statement both checks the token and marks it used, so two parallel
        # requests cannot both succeed.
        used = await conn.fetchrow(
            """UPDATE auth.refresh_tokens t SET used_at = now()
               FROM auth.users u
               WHERE t.token_hash = $1 AND t.used_at IS NULL AND t.revoked_at IS NULL
                 AND t.expires_at > now() AND u.id = t.user_id AND NOT u.disabled
               RETURNING t.user_id, t.family_id, u.tier""",
            token_hash,
        )
        if used:
            return await issue_tokens(conn, used["user_id"], used["tier"], used["family_id"])
        # A token that was already used has been copied: either the thief or the
        # owner is holding the newer one. We cannot tell which, so both are logged out.
        await revoke_family(conn, token_hash)
    # Raised outside the block on purpose. Inside, it would roll the revocation back.
    raise ApiError(401, "bad_refresh_token", "Please log in again")


@app.post("/internal/logout", status_code=204, dependencies=[from_gateway])
async def logout(body: RefreshRequest):
    await revoke_family(app.state.db, hashlib.sha256(body.refresh_token.encode()).digest())


def password_matches(stored_hash: str, password: str) -> bool:
    try:
        return hasher.verify(stored_hash, password)
    except VerificationError:
        return False


async def revoke_family(conn, token_hash: bytes) -> None:
    await conn.execute(
        """UPDATE auth.refresh_tokens SET revoked_at = now()
           WHERE revoked_at IS NULL AND family_id =
               (SELECT family_id FROM auth.refresh_tokens WHERE token_hash = $1)""",
        token_hash,
    )


async def issue_tokens(conn, user_id, tier: str, family) -> dict:
    refresh_token = secrets.token_urlsafe(32)
    await conn.execute(
        """INSERT INTO auth.refresh_tokens (token_hash, family_id, user_id, expires_at)
           VALUES ($1, $2, $3, now() + make_interval(days => $4))""",
        hashlib.sha256(refresh_token.encode()).digest(),
        family,
        user_id,
        REFRESH_DAYS,
    )
    return {
        "access_token": access_token(str(user_id), tier),
        "refresh_token": refresh_token,
        "token_type": "bearer",
        "expires_in": ACCESS_SECONDS,
    }
