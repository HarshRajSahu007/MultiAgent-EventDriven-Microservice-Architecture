"""Audit service: moves events from the Redis stream into Postgres.

Every service writes one event per step (see common/audit.py): the model call an agent
made, each tool call and how it went, each delegation to another agent, every guardrail
decision, every approval asked for and given, every refund. Together they answer "who did
what, for whom, and why" for any task, across all the services involved.

Redis keeps every event until this service confirms it. If the service stops between
reading and confirming, another copy picks the events up again after a minute. They
may then be written twice, so the event ID makes the second write a no-op.
"""

import asyncio
import json
import logging
import socket
from contextlib import asynccontextmanager
from datetime import datetime

import asyncpg
import redis.asyncio as redis
from prometheus_client import Counter, Gauge
from redis.exceptions import ResponseError

from common.config import secret
from common.telemetry import log
from common.web import create_app

STREAM, GROUP, ME = "audit", "audit-writers", socket.gethostname()
BATCH = 200
WRITTEN = Counter("audit_events_written_total", "Events stored")
WAITING = Gauge("audit_queue_length", "Events not yet stored")

INSERT = """
INSERT INTO audit.events (
    event_id, at, request_id, actor, action, user_id, task_id, target, outcome, detail,
    cost_usd, latency_ms
) VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10, $11, $12)
ON CONFLICT DO NOTHING
"""


@asynccontextmanager
async def lifespan(app):
    app.state.db = await asyncpg.create_pool(secret("DATABASE_URL"), min_size=1, max_size=2)
    app.state.redis = redis.from_url(secret("REDIS_URL", min_length=8))
    app.state.worker = asyncio.create_task(work_forever(app.state.redis, app.state.db))
    yield
    app.state.worker.cancel()
    await app.state.db.close()
    await app.state.redis.aclose()


async def ready():
    if app.state.worker.done():
        raise RuntimeError("the worker stopped")


app = create_app("audit", lifespan=lifespan, ready=ready)


async def work_forever(queue: redis.Redis, db: asyncpg.Pool) -> None:
    while True:
        try:
            await create_group(queue)
            while True:
                # Before the work, so that the number keeps rising if storing fails.
                WAITING.set(await queue.xlen(STREAM))
                await store(queue, db, await next_batch(queue))
        except Exception:
            # Database restart, network trouble... nothing is lost, so wait and go on.
            log("audit_worker_error", level=logging.ERROR, exc_info=True)
            await asyncio.sleep(2)


async def create_group(queue: redis.Redis) -> None:
    try:
        await queue.xgroup_create(STREAM, GROUP, id="0", mkstream=True)
    except ResponseError as exc:
        if "BUSYGROUP" not in str(exc):  # it already exists, which is fine
            raise


async def next_batch(queue: redis.Redis) -> list:
    # First whatever another copy read but never confirmed, then new events.
    _, abandoned, _ = await queue.xautoclaim(STREAM, GROUP, ME, min_idle_time=60_000, count=BATCH)
    if abandoned:
        return abandoned
    found = await queue.xreadgroup(GROUP, ME, {STREAM: ">"}, count=BATCH, block=1000)
    return found[0][1] if found else []


async def store(queue: redis.Redis, db: asyncpg.Pool, batch: list) -> None:
    if not batch:
        return
    ids = [entry_id for entry_id, _ in batch]
    rows = [as_row(json.loads(fields[b"event"])) for _, fields in batch]
    await db.executemany(INSERT, rows)  # one transaction: all rows or none
    async with queue.pipeline() as pipe:
        await pipe.xack(STREAM, GROUP, *ids).xdel(STREAM, *ids).execute()
    WRITTEN.inc(len(rows))


def as_row(event: dict) -> tuple:
    return (
        event["event_id"],
        datetime.fromisoformat(event["at"]),
        event["request_id"],
        event["actor"],
        event["action"],
        event.get("user_id"),
        event.get("task_id"),
        event.get("target"),
        event["outcome"],
        json.dumps(event.get("detail") or {}),
        event.get("cost_usd"),
        event.get("latency_ms"),
    )
