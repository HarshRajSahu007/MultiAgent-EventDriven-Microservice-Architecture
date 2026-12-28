"""Spending limits in money, not in tokens: for everybody, per person, and per task.

A message to the large model costs twenty times as much as one to the small model.
A token limit would treat them the same; a limit in dollars does not.

The limit per task is what stops a runaway agent. Agents call models in a loop, and
a loop that never ends, or two agents that keep asking each other, would otherwise burn
through the person's whole daily budget in one go.

Each call first reserves the most it could cost, and corrects that once the real
cost is known. Counting only afterwards would leave a gap: someone could start a
hundred answers at once, and every one of them would see an untouched budget.
"""

import logging
from contextlib import asynccontextmanager
from datetime import UTC, datetime

import anyio
import redis.asyncio as redis
from redis.exceptions import RedisError

from common.telemetry import log
from common.web import ApiError

# Amounts are whole millionths of a dollar. KEYS[1] is everybody together, KEYS[2]
# the person, KEYS[3] the task. Returns the number of the limit that was hit, or 0.
RESERVE = """
local amount = tonumber(ARGV[1])
for i, key in ipairs(KEYS) do
  local spent = tonumber(redis.call('GET', key) or '0')
  if spent + amount > tonumber(ARGV[1 + i]) then return i end
end
for _, key in ipairs(KEYS) do
  redis.call('INCRBY', key, amount)
  redis.call('EXPIRE', key, 172800)
end
return 0
"""


class Bill:
    """The running total for one call. Whoever makes the call keeps it up to date."""

    cost = 0


class Budget:
    def __init__(
        self,
        client: redis.Redis,
        total_usd: float,
        per_person_usd: dict[str, float],
        per_task_usd: float,
    ):
        self.redis = client
        self._reserve = client.register_script(RESERVE)
        self.total = round(total_usd * 1e6)
        self.per_person = {tier: round(usd * 1e6) for tier, usd in per_person_usd.items()}
        self.per_task = round(per_task_usd * 1e6)

    @asynccontextmanager
    async def reserve(self, amount: int, task=None):
        """Without a task, only the total counts. The judge uses that: checking a
        message is our cost, not the person's."""
        day = datetime.now(UTC).date().isoformat()
        keys, limits = [f"spend:{day}:everybody"], [self.total]
        if task:
            keys += [f"spend:{day}:{task.user}", f"spend:task:{task.task}"]
            limits += [self.per_person[task.tier], self.per_task]
        try:
            hit = await self._reserve(keys=keys, args=[amount, *limits])
        except (RedisError, OSError) as exc:
            # Unlike the rate limiter, this fails closed. Without the counter there
            # is no limit on the bill at all.
            raise ApiError(503, "unavailable", "Please try again in a moment", 5) from exc
        if hit == 1:
            raise ApiError(
                503, "daily_capacity", "We reached today's capacity. Try tomorrow.", 3600
            )
        if hit == 2:
            raise ApiError(429, "daily_limit", "You reached your daily limit. Try tomorrow.", 3600)
        if hit == 3:
            raise ApiError(
                429, "task_budget", "This question needed more work than we allow for one question."
            )

        bill = Bill()
        try:
            yield bill
        finally:
            with anyio.CancelScope(shield=True):
                await self._settle(keys, bill.cost - amount)

    async def _settle(self, keys: list[str], difference: int) -> None:
        try:
            async with self.redis.pipeline() as pipe:
                for key in keys:
                    pipe.incrby(key, difference)
                await pipe.execute()
        except (RedisError, OSError):
            # The full reservation stays on the books: too high, never too low.
            log("budget_not_settled", level=logging.WARNING)
