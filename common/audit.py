"""Every step an agent takes leaves a record: who acted, for whom, on what, and how it went.

With one model call per message, the audit trail was one line per message. With agents,
one question can mean ten model calls, five tool calls and a refund, made by three
different services. Without a record per step you cannot answer "why was this refunded?".

Records hold names, numbers and outcomes, never what anyone wrote: the audit table is
kept for years, and is read by more people than the conversations are.

Events go into a Redis stream, and the audit service moves them into an insert-only table.
"""

import json
import logging
import uuid
from datetime import UTC, datetime

import redis.asyncio as redis
from prometheus_client import Counter
from redis.exceptions import RedisError

from common.telemetry import log, request_id

STREAM = "audit"
DROPPED = Counter("audit_events_dropped_total", "Audit events that could not be queued")


class Audit:
    def __init__(self, client: redis.Redis, actor: str):
        self.redis, self.actor = client, actor

    async def record(
        self,
        action: str,
        *,
        user: str | None = None,
        task: str | None = None,
        target: str | None = None,
        outcome: str = "ok",
        cost_usd: float | None = None,
        latency_ms: float | None = None,
        **detail,
    ) -> None:
        event = {
            "event_id": str(uuid.uuid4()),
            "at": datetime.now(UTC).isoformat(),
            "request_id": request_id.get(),
            "actor": self.actor,
            "action": action,
            "user_id": user,
            "task_id": task,
            "target": target,
            "outcome": outcome,
            "detail": detail,
            "cost_usd": cost_usd,
            "latency_ms": round(latency_ms) if latency_ms is not None else None,
        }
        try:
            await self.redis.xadd(STREAM, {"event": json.dumps(event, default=str)})
        except (RedisError, OSError):
            # The step itself already happened (a refund is also recorded in its own
            # table), so losing this line is bad but not worth failing the task for.
            DROPPED.inc()
            log("audit_event_dropped", level=logging.WARNING, action=action)
