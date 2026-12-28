"""What the orchestrator's API and its workers share: the task table, the queue, the events.

    gateway ──► API ──► queue (Redis stream) ──► worker runs the lead agent
                 │                                   │
                 └──── events (one Redis stream per task) ◄──┘──► person (server-sent events)

The queue is a Redis stream with a consumer group. A worker that takes a task but dies
before finishing it never confirms it, so another worker takes it over (worker.py).
Events are a stream per task, so a person who loses the connection can come back and
read on from the last event they saw.
"""

import json
from contextlib import asynccontextmanager

import asyncpg
import redis.asyncio as redis

QUEUE, GROUP = "lead:tasks", "lead-workers"
OPEN = ("queued", "running", "waiting_approval")
TERMINAL_EVENTS = ("done", "blocked")
EVENT_DAYS = 1


def events_key(task_id: str) -> str:
    return f"events:{task_id}"


async def enqueue(client: redis.Redis, job: dict) -> None:
    # No MAXLEN here: trimming a work queue would silently drop work. The API refuses new
    # tasks instead when the backlog is too long (see app.py).
    await client.xadd(QUEUE, {"job": json.dumps(job)})


async def publish(client: redis.Redis, task_id: str, kind: str, **data) -> None:
    key = events_key(task_id)
    async with client.pipeline(transaction=False) as pipe:
        pipe.xadd(key, {"type": kind, "data": json.dumps({"task_id": task_id, **data})}, maxlen=500)
        pipe.expire(key, EVENT_DAYS * 86400)
        await pipe.execute()


async def ensure_group(client: redis.Redis) -> None:
    try:
        await client.xgroup_create(QUEUE, GROUP, id="0", mkstream=True)
    except redis.ResponseError as exc:
        if "BUSYGROUP" not in str(exc):
            raise


async def backlog(client: redis.Redis) -> int:
    """Tasks waiting that no worker has taken yet."""
    for group in await client.xinfo_groups(QUEUE):
        if group["name"] in (GROUP, GROUP.encode()):
            return int(group.get("lag") or 0)
    return 0


class Store:
    """The task table, always read and written as one person (row-level security)."""

    def __init__(self, pool: asyncpg.Pool):
        self.pool = pool

    @asynccontextmanager
    async def as_user(self, user: str):
        async with self.pool.acquire() as conn, conn.transaction():
            await conn.execute("SELECT set_config('app.user_id', $1, true)", user)
            yield conn

    async def open_conversation(self, user: str, conversation: str, title: str) -> bool:
        """Creates the conversation, or confirms it is this person's. False if it is not."""
        async with self.as_user(user) as conn:
            await conn.execute(
                "INSERT INTO agents.conversations (id, user_id, title) VALUES ($1, $2, $3)"
                " ON CONFLICT (id) DO NOTHING",
                conversation,
                user,
                title[:80],
            )
            return bool(
                await conn.fetchval(
                    "SELECT 1 FROM agents.conversations WHERE id = $1", conversation
                )
            )

    async def add_task(
        self, user: str, task: str, conversation: str, question: str, status: str
    ) -> None:
        async with self.as_user(user) as conn:
            await conn.execute(
                "INSERT INTO agents.tasks (id, conversation_id, user_id, status, question)"
                " VALUES ($1, $2, $3, $4, $5)",
                task,
                conversation,
                user,
                status,
                question,
            )
            await conn.execute(
                "UPDATE agents.conversations SET updated_at = now() WHERE id = $1", conversation
            )

    async def open_task(self, user: str, conversation: str):
        async with self.as_user(user) as conn:
            return await conn.fetchrow(
                "SELECT * FROM agents.tasks WHERE conversation_id = $1 AND status = ANY($2::text[])",
                conversation,
                list(OPEN),
            )

    async def count_open(self, user: str) -> int:
        async with self.as_user(user) as conn:
            return await conn.fetchval(
                "SELECT count(*) FROM agents.tasks WHERE status IN ('queued', 'running')"
            )

    async def get(self, user: str, task: str):
        async with self.as_user(user) as conn:
            return await conn.fetchrow("SELECT * FROM agents.tasks WHERE id = $1", task)

    async def update(
        self, user: str, task: str, *, only_if: tuple[str, ...] | None = None, **fields
    ) -> bool:
        """Changes a task; with only_if, only while it is in one of those states."""
        names = list(fields)
        sets = ", ".join(f"{name} = ${i + 2}" for i, name in enumerate(names))
        values = [
            json.dumps(v) if name == "pending" and v is not None else v
            for name, v in fields.items()
        ]
        query = f"UPDATE agents.tasks SET {sets}, updated_at = now() WHERE id = $1"  # noqa: S608 - names are ours
        if only_if:
            query += f" AND status = ANY(${len(names) + 2}::text[])"
            values.append(list(only_if))
        async with self.as_user(user) as conn:
            return (await conn.execute(query, task, *values)) == "UPDATE 1"

    async def conversations(self, user: str):
        async with self.as_user(user) as conn:
            return await conn.fetch(
                "SELECT id, title, updated_at FROM agents.conversations ORDER BY updated_at DESC LIMIT 50"
            )

    async def history(self, user: str, conversation: str):
        async with self.as_user(user) as conn:
            if not await conn.fetchval(
                "SELECT 1 FROM agents.conversations WHERE id = $1", conversation
            ):
                return None
            return await conn.fetch(
                "SELECT id, status, question, answer, created_at FROM agents.tasks"
                " WHERE conversation_id = $1 ORDER BY created_at",
                conversation,
            )

    async def delete_conversation(self, user: str, conversation: str) -> bool:
        async with self.as_user(user) as conn:
            return (
                await conn.execute("DELETE FROM agents.conversations WHERE id = $1", conversation)
            ) == "DELETE 1"
