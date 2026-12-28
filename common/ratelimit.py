"""A token bucket shared by all replicas through Redis.

Each person has a bucket that refills at a steady rate. A request takes one
token; an empty bucket means "wait". Short bursts are fine, constant load is not.
"""

import time

import redis.asyncio as redis
from redis.exceptions import RedisError

from common.telemetry import log
from common.web import ApiError

# Redis runs a script as one step, so two replicas can never both spend the last
# token. Doing this with GET and SET from Python would allow exactly that.
# The clock is Redis's own: replicas do not need to agree on the time.
TAKE = """
local rate, burst = tonumber(ARGV[1]), tonumber(ARGV[2])
local t = redis.call('TIME')
local now = tonumber(t[1]) + tonumber(t[2]) / 1000000
local saved = redis.call('HMGET', KEYS[1], 'tokens', 'at')
local tokens = tonumber(saved[1]) or burst
local at = tonumber(saved[2]) or now
tokens = math.min(burst, tokens + math.max(0, now - at) * rate)
local wait = 0
if tokens >= 1 then tokens = tokens - 1 else wait = (1 - tokens) / rate end
redis.call('HSET', KEYS[1], 'tokens', tokens, 'at', now)
redis.call('PEXPIRE', KEYS[1], math.ceil(burst / rate * 1000) + 1000)
return tostring(wait)
"""


class RateLimiter:
    def __init__(self, client: redis.Redis):
        self._take = client.register_script(TAKE)
        self._local: dict[str, tuple[float, float]] = {}

    async def wait_time(self, key: str, per_minute: float, burst: int) -> float:
        """Seconds to wait before the next request; 0 means go ahead."""
        rate = per_minute / 60
        try:
            return float(await self._take(keys=[f"rate:{key}"], args=[rate, burst]))
        except (RedisError, OSError):
            # Redis is down. Turning everyone away would be an outage, and letting
            # everyone in would be an open door. So each replica counts on its own:
            # less exact, still limited.
            log("ratelimit_using_local_fallback")
            return self._take_locally(key, rate, burst)

    async def check(self, key: str, per_minute: float, burst: int) -> None:
        if wait := await self.wait_time(key, per_minute, burst):
            raise ApiError(429, "rate_limited", "Too many requests. Please slow down.", wait)

    def _take_locally(self, key: str, rate: float, burst: int) -> float:
        if len(self._local) > 50_000:  # never let an attacker grow this without end
            self._local.clear()
        now = time.monotonic()
        tokens, at = self._local.get(key, (float(burst), now))
        tokens = min(burst, tokens + (now - at) * rate)
        allowed = tokens >= 1
        self._local[key] = (tokens - 1 if allowed else tokens, now)
        return 0.0 if allowed else (1 - tokens) / rate
