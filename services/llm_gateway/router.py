"""Chooses a model, moves on to the next one when it fails, and keeps count.

Agents make many short calls, and each one either works or is retried here, so an agent
never sees a provider hiccup. A call is only retried before it has produced anything, and
agent calls are not streamed, so a failure can always be hidden by trying again or by
using another model.
"""

import asyncio
import logging
import math
import random
import time

from prometheus_client import Counter, Gauge, Histogram

from common.identity import TaskContext
from common.telemetry import log
from common.web import ApiError
from services.llm_gateway.budget import Budget
from services.llm_gateway.providers import Completion, ProviderError, Usage, estimate_tokens

CALLS = Counter("llm_calls_total", "Calls to models", ["model", "agent", "outcome"])
TOKENS = Counter("llm_tokens_total", "Tokens used", ["model", "agent", "direction"])
COST = Counter("llm_cost_usd_total", "Money spent", ["model", "agent"])
LATENCY = Histogram(
    "llm_call_seconds", "Time per model call", ["model"], buckets=(0.5, 1, 2, 4, 8, 15, 30, 60)
)
CIRCUIT_OPEN = Gauge("llm_circuit_open", "1 while a model is being avoided", ["model"])

TRIES_PER_MODEL = 2


class CircuitBreaker:
    """Stops calling a model that keeps failing.

    Otherwise every agent would wait for the same timeout before the fallback gets its
    turn, and a struggling provider would be hit even harder. After a pause, one request
    is let through to see whether the model is back.
    """

    def __init__(self, model: str, failures: int = 5, pause: float = 20):
        self.model, self.limit, self.pause = model, failures, pause
        self.failures, self.closed_until = 0, 0.0

    def allows_call(self) -> bool:
        if self.failures < self.limit:
            return True
        if time.monotonic() < self.closed_until:
            return False
        self.closed_until = time.monotonic() + self.pause  # this caller is the test
        return True

    def succeeded(self) -> None:
        self.failures = 0
        CIRCUIT_OPEN.labels(self.model).set(0)

    def failed(self, wait: float | None) -> None:
        # "Come back in 30 seconds" is a clear answer, so do not ask four more times.
        self.failures = self.limit if wait else self.failures + 1
        if self.failures >= self.limit:
            self.closed_until = time.monotonic() + (wait or self.pause)
            CIRCUIT_OPEN.labels(self.model).set(1)


class Router:
    def __init__(self, routes, models, providers, budget: Budget, call_seconds: float = 60):
        self.routes, self.models, self.providers = routes, models, providers
        self.budget, self.call_seconds = budget, call_seconds
        self.breakers = {m: CircuitBreaker(m) for route in routes.values() for m in route}

    async def complete(
        self,
        task: TaskContext,
        agent: str,
        route: str,
        system: str,
        messages,
        tools,
        max_tokens: int,
    ) -> dict:
        size = len(system) + len(str(messages)) + len(str(tools))
        for model in self.routes[route]:
            for attempt in range(TRIES_PER_MODEL):
                if not self.breakers[model].allows_call():
                    break
                if attempt:
                    # A random pause, so a thousand failed calls do not all return at once.
                    await asyncio.sleep(random.uniform(0.05, 0.25))
                out = min(max_tokens, self.models[model]["max_output"])
                worst_case = self._cost(model, estimate_tokens(size), out)
                async with self.budget.reserve(worst_case, task) as bill:
                    try:
                        result = await self._call(model, system, messages, tools, out)
                    except ProviderError as exc:
                        CALLS.labels(model, agent, exc.reason).inc()
                        if not exc.retry_same:
                            break  # over the limit or a wrong key: go on to the next model
                        continue
                    bill.cost = self._record(model, agent, result.usage)
                return {
                    "content": result.content,
                    "stop_reason": result.stop_reason,
                    "model": model,
                    "input_tokens": result.usage.input_tokens,
                    "output_tokens": result.usage.output_tokens,
                    "cost_usd": bill.cost / 1e6,
                }
        raise ApiError(503, "model_unavailable", "The AI model is not available right now.", 10)

    async def classify(self, system: str, text: str, labels: list[str]) -> str | None:
        """The judge's call. One try per model: a late verdict is as good as none."""
        for model in self.routes["judge"]:
            if not self.breakers[model].allows_call():
                continue
            provider, _, name = model.partition("/")
            worst_case = self._cost(model, estimate_tokens(len(system) + len(text)), 1024)
            async with self.budget.reserve(worst_case) as bill:
                try:
                    async with asyncio.timeout(6):
                        label, usage = await self.providers[provider].classify(
                            name, system, text, labels
                        )
                except (ProviderError, TimeoutError) as exc:
                    self._failed(model, exc)
                    continue
                self.breakers[model].succeeded()
                bill.cost = self._record(model, "judge", usage)
                return label
        return None

    async def _call(self, model, system, messages, tools, max_tokens) -> Completion:
        provider, _, name = model.partition("/")
        started = time.perf_counter()
        try:
            async with asyncio.timeout(self.call_seconds):
                result = await self.providers[provider].complete(
                    name, system, messages, tools, max_tokens
                )
        except (ProviderError, TimeoutError) as exc:
            raise self._failed(model, exc) from exc
        self.breakers[model].succeeded()
        LATENCY.labels(model).observe(time.perf_counter() - started)
        return result

    def _failed(self, model: str, exc: Exception) -> ProviderError:
        if isinstance(exc, TimeoutError):
            exc = ProviderError("timeout", retry_same=False)
        self.breakers[model].failed(exc.wait)
        log("model_failed", level=logging.WARNING, model=model, reason=exc.reason)
        return exc

    def _cost(self, model: str, tokens_in: int, tokens_out: int) -> int:
        """In millionths of a dollar, rounded up."""
        price = self.models[model]
        return math.ceil(tokens_in * price["input"] + tokens_out * price["output"])

    def _record(self, model: str, agent: str, usage: Usage) -> int:
        cost = self._cost(model, usage.input_tokens, usage.output_tokens)
        CALLS.labels(model, agent, "ok").inc()
        TOKENS.labels(model, agent, "input").inc(usage.input_tokens)
        TOKENS.labels(model, agent, "output").inc(usage.output_tokens)
        COST.labels(model, agent).inc(cost / 1e6)
        return cost
