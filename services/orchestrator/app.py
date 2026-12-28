"""Orchestrator API: takes questions in, and lets people follow and steer their tasks.

It does no agent work itself. It checks the question with the guardrails, records the
task, puts it on the queue, and answers right away with the task's ID. Workers
(worker.py) run the lead agent; the person follows along through server-sent events.

Why a queue between the two: a task takes seconds to minutes and makes several model
calls. Holding a web request open for each one would tie up connections, lose the task on
every deploy, and scale on the wrong signal. A queue absorbs bursts, survives restarts,
and lets the workers scale on what matters: how much work is waiting.
"""

import asyncio
import json
from contextlib import asynccontextmanager
from uuid import UUID

import asyncpg
import redis.asyncio as redis
from fastapi import Depends, Query, Request
from pydantic import BaseModel, ConfigDict, Field

from agents.memory import open_memory
from common.audit import Audit
from common.clients import ServiceClient
from common.config import env, secret
from common.identity import (
    GRANT_HEADER,
    Caller,
    Identity,
    RequireCaller,
    RequireTask,
    TaskContext,
    TokenError,
)
from common.web import ApiError, ClosingStream, create_app
from services.orchestrator import tasks
from services.orchestrator.tasks import Store, enqueue, publish

MAX_OPEN_PER_PERSON = int(env("MAX_OPEN_TASKS", "2"))
MAX_BACKLOG = int(env("MAX_BACKLOG", "5000"))
STREAM_SECONDS = 600

identity = Identity.from_environment()


@asynccontextmanager
async def lifespan(app):
    app.state.db = await asyncpg.create_pool(secret("DATABASE_URL"), min_size=1, max_size=20)
    app.state.store = Store(app.state.db)
    app.state.redis = redis.from_url(secret("REDIS_URL", min_length=8), socket_timeout=20)
    app.state.audit = Audit(app.state.redis, "orchestrator")
    app.state.guard = ServiceClient(
        identity, service="guardrails", url=env("GUARDRAILS_URL"), timeout=8
    )
    # Only to forget conversations: the workers own the lead agent's memory.
    app.state.memory, app.state.memory_pool = await open_memory("lead_memory", max_connections=2)
    await tasks.ensure_group(app.state.redis)
    yield
    await app.state.guard.close()
    await app.state.memory_pool.close()
    await app.state.redis.aclose()
    await app.state.db.close()


async def ready():
    await app.state.redis.ping()
    await app.state.db.fetchval("SELECT 1")


app = create_app("orchestrator", lifespan=lifespan, ready=ready)
with_task = RequireTask(identity, "gateway")
from_gateway = RequireCaller(identity, "gateway")


class Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


class NewTask(Strict):
    message: str = Field(min_length=1, max_length=4000)


class Answer(Strict):
    approve: bool


@app.post("/internal/tasks", status_code=202)
async def create_task(body: NewTask, task: TaskContext = Depends(with_task)):
    store: Store = app.state.store
    if not await store.open_conversation(task.user, task.conversation, body.message):
        raise ApiError(404, "not_found", "There is no such conversation")

    verdict = (
        await app.state.guard.call(
            "POST", "/internal/check/input", json={"text": body.message}, task=task
        )
    ).json()
    if verdict["action"] == "block":
        await store.add_task(task.user, task.task, task.conversation, "[blocked]", "blocked")
        await publish(app.state.redis, task.task, "blocked", reason=verdict["reason"])
        await app.state.audit.record(
            "task.blocked",
            user=task.user,
            task=task.task,
            outcome=verdict["reason"],
            policy=verdict["policy_version"],
        )
        return {
            "task_id": task.task,
            "conversation_id": task.conversation,
            "status": "blocked",
            "reason": verdict["reason"],
            "support": verdict["support"],
        }

    # Limits that protect everybody: tasks per person, and work waiting in the queue.
    if await store.count_open(task.user) >= MAX_OPEN_PER_PERSON:
        raise ApiError(429, "too_many_tasks", "Please wait for your other questions to finish.", 5)
    if await tasks.backlog(app.state.redis) > MAX_BACKLOG:
        raise ApiError(503, "busy", "We are very busy. Please try again in a minute.", 30)

    # One task at a time per conversation. A new question replaces one that waits for an
    # approval: the person moved on, and the old proposal may no longer be what they want.
    if open_task := await store.open_task(task.user, task.conversation):
        if open_task["status"] != "waiting_approval":
            raise ApiError(
                409, "busy_conversation", "Please wait for the answer to your last question."
            )
        await expire(task.user, str(open_task["id"]))
    try:
        await store.add_task(task.user, task.task, task.conversation, verdict["text"], "queued")
    except asyncpg.UniqueViolationError as exc:
        raise ApiError(
            409, "busy_conversation", "Please wait for the answer to your last question."
        ) from exc

    job = {
        "kind": "start",
        "task": task.task,
        "user": task.user,
        "token": task.token,
        "question": verdict["text"],
    }
    await enqueue(app.state.redis, job)
    await publish(app.state.redis, task.task, "queued")
    await app.state.audit.record(
        "task.created",
        user=task.user,
        task=task.task,
        findings=verdict["findings"],
        policy=verdict["policy_version"],
    )
    return {"task_id": task.task, "conversation_id": task.conversation, "status": "queued"}


async def expire(user: str, task_id: str) -> None:
    if await app.state.store.update(user, task_id, only_if=("waiting_approval",), status="expired"):
        await publish(app.state.redis, task_id, "done", status="expired")


@app.get("/internal/tasks/{task_id}")
async def get_task(task_id: UUID, caller: Caller = Depends(from_gateway)):
    row = await app.state.store.get(caller.user, task_id)
    if row is None:
        raise ApiError(404, "not_found", "There is no such task")
    return shown(row)


def shown(row) -> dict:
    pending = json.loads(row["pending"]) if row["pending"] else None
    return {
        "task_id": str(row["id"]),
        "conversation_id": str(row["conversation_id"]),
        "status": row["status"],
        "question": row["question"],
        "answer": row["answer"],
        "approval": (
            {k: pending[k] for k in ("summary", "proposal", "expires_at")}
            if pending and row["status"] == "waiting_approval"
            else None
        ),
        "cost_usd": float(row["cost_usd"]),
        "created_at": row["created_at"].isoformat(),
    }


@app.get("/internal/tasks/{task_id}/events")
async def events(
    task_id: UUID,
    after: str = Query("0", pattern=r"^\d+(-\d+)?$"),
    caller: Caller = Depends(from_gateway),
):
    """Server-sent events, from just after `after` (the last event ID the client saw)."""
    if await app.state.store.get(caller.user, task_id) is None:
        raise ApiError(404, "not_found", "There is no such task")
    return ClosingStream(follow(str(task_id), after), "text/event-stream")


async def follow(task_id: str, after: str):
    key, last = tasks.events_key(task_id), after
    deadline = asyncio.get_running_loop().time() + STREAM_SECONDS
    while asyncio.get_running_loop().time() < deadline:
        found = await app.state.redis.xread({key: last}, count=50, block=15_000)
        if not found:
            yield ": still working\n\n"  # keeps proxies from closing a quiet connection
            continue
        for entry_id, fields in found[0][1]:
            last = entry_id.decode()
            kind = fields[b"type"].decode()
            yield f"id: {last}\nevent: {kind}\ndata: {fields[b'data'].decode()}\n\n"
            if kind in tasks.TERMINAL_EVENTS:
                return


@app.post("/internal/tasks/{task_id}/approval", status_code=202)
async def answer(
    task_id: UUID, body: Answer, request: Request, task: TaskContext = Depends(with_task)
):
    """The person's yes or no. A yes comes with the gateway's grant for the one proposal
    this task is waiting for; the agents pass it on to the tool, which checks it again."""
    if str(task_id) != task.task:
        raise ApiError(403, "task_mismatch", "The task token is for another task")
    row = await app.state.store.get(task.user, task_id)
    if row is None:
        raise ApiError(404, "not_found", "There is no such task")
    if row["status"] != "waiting_approval":
        raise ApiError(409, "nothing_to_approve", "This task is not waiting for an answer")
    grant = request.headers.get(GRANT_HEADER) if body.approve else None
    if body.approve:
        pending = json.loads(row["pending"])
        try:
            claims = identity.verify(
                grant or "", typ="grant+jwt", audience="orders-tools", issuers={"gateway"}
            )
        except TokenError as exc:
            raise ApiError(400, "bad_grant", "The approval is not valid") from exc
        if (claims["sub"], claims["task"], claims["pid"]) != (task.user, task.task, pending["pid"]):
            raise ApiError(400, "bad_grant", "The approval is for something else")
    if not await app.state.store.update(
        task.user, task_id, only_if=("waiting_approval",), status="queued"
    ):
        raise ApiError(409, "nothing_to_approve", "This task is not waiting for an answer")

    job = {
        "kind": "resume",
        "task": task.task,
        "user": task.user,
        "token": task.token,
        "approved": body.approve,
        "grant": grant,
    }
    await enqueue(app.state.redis, job)
    await publish(
        app.state.redis,
        task.task,
        "step",
        agent="lead",
        text="Thanks, carrying on." if body.approve else "All right, I will not do that.",
    )
    await app.state.audit.record(
        "approval.answered",
        user=task.user,
        task=task.task,
        outcome="approved" if body.approve else "declined",
    )
    return {"status": "queued"}


@app.post("/internal/tasks/{task_id}/cancel", status_code=202)
async def cancel(task_id: UUID, caller: Caller = Depends(from_gateway)):
    row = await app.state.store.get(caller.user, task_id)
    if row is None:
        raise ApiError(404, "not_found", "There is no such task")
    if row["status"] == "waiting_approval":
        await app.state.store.update(
            caller.user, task_id, only_if=("waiting_approval",), status="cancelled"
        )
        await publish(app.state.redis, str(task_id), "done", status="cancelled")
    elif row["status"] in ("queued", "running"):
        # The worker checks this before each step of the agent.
        await app.state.redis.set(f"cancel:{task_id}", "1", ex=3600)
    return {"status": "cancelling"}


@app.get("/internal/conversations")
async def conversations(caller: Caller = Depends(from_gateway)):
    rows = await app.state.store.conversations(caller.user)
    return {
        "conversations": [
            {"id": str(r["id"]), "title": r["title"], "updated_at": r["updated_at"].isoformat()}
            for r in rows
        ]
    }


@app.get("/internal/conversations/{conversation_id}")
async def conversation(conversation_id: UUID, caller: Caller = Depends(from_gateway)):
    rows = await app.state.store.history(caller.user, conversation_id)
    if rows is None:
        raise ApiError(404, "not_found", "There is no such conversation")
    return {
        "id": str(conversation_id),
        "tasks": [
            {
                "task_id": str(r["id"]),
                "status": r["status"],
                "question": r["question"],
                "answer": r["answer"],
                "created_at": r["created_at"].isoformat(),
            }
            for r in rows
        ],
    }


@app.delete("/internal/conversations/{conversation_id}", status_code=204)
async def forget(conversation_id: UUID, caller: Caller = Depends(from_gateway)):
    if not await app.state.store.delete_conversation(caller.user, conversation_id):
        raise ApiError(404, "not_found", "There is no such conversation")
    # The agent's memory of it goes too, not only the visible history.
    await app.state.memory.adelete_thread(f"conv:{conversation_id}")
