"""Orchestrator workers: take tasks from the queue and run the lead agent on them.

Each worker runs many tasks at once (WORKER_CONCURRENCY), because a task spends nearly all
its time waiting for models and other agents. Workers are scaled on the queue (KEDA, see
deploy/k8s), not on processor load, which says little about waiting work.

Nothing is lost when a worker dies:
  - A task is confirmed (XACK) only once it is finished or parked for an approval.
  - While it runs, the worker touches it every 15 seconds. A task nobody has touched for a
    minute was abandoned, and another worker takes it over (XAUTOCLAIM).
  - The lead agent's memory is checkpointed in Postgres after every step, so the new worker
    carries on from the last step instead of starting again.
  - A task that keeps failing is given up after three tries, so one bad task cannot keep
    the workers busy for ever.
"""

import asyncio
import json
import logging
import socket
from contextlib import asynccontextmanager

import asyncpg
import httpx
import redis.asyncio as redis
from langgraph.types import Command
from prometheus_client import Counter, Gauge

from agents.context import RunContext
from agents.graph import build, final_answer, interrupted, new_task_input, run_config
from agents.memory import open_memory
from agents.runtime import AgentRuntime, spec
from agents.tools_a2a import AgentDelegate
from common.config import env, secret
from common.identity import Identity, TokenError, task_from_token
from common.telemetry import log, request_id
from common.web import ApiError, create_app
from services.orchestrator import tasks
from services.orchestrator.tasks import GROUP, QUEUE, Store, publish

CONCURRENCY = int(env("WORKER_CONCURRENCY", "40"))
RUN_SECONDS = float(env("RUN_SECONDS", "150"))  # one run of the lead agent, at most
ABANDONED_MS = int(env("ABANDONED_MS", "60000"))
MAX_TRIES = 3
ME = f"{socket.gethostname()}-{env('PORT', '0')}"

RUNNING = Gauge("lead_tasks_running", "Tasks this worker is running")
FINISHED = Counter("lead_tasks_finished_total", "Task runs by result", ["result"])
TAKEN_OVER = Counter("lead_tasks_taken_over_total", "Tasks taken over from a worker that stopped")
BACKLOG = Gauge("lead_queue_backlog", "Tasks in the queue that no worker has taken yet")

identity = Identity.from_environment()
runtime = AgentRuntime(identity)
HUMAN = "I'm sorry, something went wrong on our side. Please try again, or ask for a person."


async def connect(delegates: list[AgentDelegate], http: httpx.AsyncClient) -> None:
    """The other agents may still be starting: keep trying for a minute."""
    for attempt in range(30):
        try:
            for delegate in delegates:
                if delegate.client is None:
                    await delegate.connect(identity, http)
            return
        except Exception as exc:  # noqa: BLE001
            log("agents_not_ready", attempt=attempt, error=type(exc).__name__)
            await asyncio.sleep(2)
    raise RuntimeError("The specialist agents are not reachable")


@asynccontextmanager
async def lifespan(app):
    app.state.db = await asyncpg.create_pool(secret("DATABASE_URL"), min_size=1, max_size=10)
    app.state.store = Store(app.state.db)
    app.state.memory, app.state.memory_pool = await open_memory(
        "lead_memory", max_connections=CONCURRENCY
    )
    app.state.http = httpx.AsyncClient(
        timeout=120, trust_env=False, limits=httpx.Limits(max_connections=CONCURRENCY * 2)
    )
    delegates = [
        AgentDelegate(
            name="ask_help_centre",
            description="Ask the help-centre agent about Northwind's policies: delivery, returns, refunds, payment, accounts.",
            agent="help-agent",
            url=env("HELP_AGENT_URL"),
            progress="Checking the help centre",
        ),
        AgentDelegate(
            name="ask_orders_agent",
            description="Ask the orders agent about this customer's orders, deliveries and refunds.",
            agent="orders-agent",
            url=env("ORDERS_AGENT_URL"),
            progress="Asking the orders team",
        ),
    ]
    await connect(delegates, app.state.http)
    app.state.spec = spec("lead", delegates)
    app.state.graph = build(
        app.state.spec, runtime.model("lead"), runtime.screen, runtime.audit, app.state.memory
    )
    await tasks.ensure_group(runtime.redis)
    app.state.stopping = asyncio.Event()
    app.state.consumer = asyncio.create_task(consume(app))
    yield
    # Deploys and scale-downs: stop taking work, give running tasks time to finish. What
    # does not finish in time is taken over by another worker, from its last checkpoint.
    app.state.stopping.set()
    await asyncio.wait([app.state.consumer], timeout=float(env("DRAIN_SECONDS", "60")))
    await app.state.http.aclose()
    await app.state.memory_pool.close()
    await app.state.db.close()
    await runtime.close()


async def ready():
    if app.state.consumer.done():
        raise RuntimeError("the consumer stopped")
    await runtime.redis.ping()


app = create_app("orchestrator-worker", lifespan=lifespan, ready=ready)


async def consume(app) -> None:
    running: dict[str, asyncio.Task] = {}
    keepalive = asyncio.create_task(touch_forever(running))
    try:
        while not app.state.stopping.is_set():
            free = CONCURRENCY - len(running)
            if free <= 0:
                await asyncio.wait(running.values(), return_when=asyncio.FIRST_COMPLETED, timeout=1)
                continue
            try:
                # First what other workers left behind, then new work.
                _, entries, _ = await runtime.redis.xautoclaim(
                    QUEUE, GROUP, ME, min_idle_time=ABANDONED_MS, count=free
                )
                if entries:
                    TAKEN_OVER.inc(len(entries))
                else:
                    found = await runtime.redis.xreadgroup(
                        GROUP, ME, {QUEUE: ">"}, count=free, block=1000
                    )
                    entries = found[0][1] if found else []
            except (redis.RedisError, OSError):
                log("queue_unavailable", level=logging.WARNING)
                await asyncio.sleep(2)
                continue
            for entry_id, fields in entries:
                key = entry_id.decode()
                if fields is None or key in running:  # deleted meanwhile, or ours already
                    continue
                running[key] = asyncio.create_task(handle(app, key, fields))
                running[key].add_done_callback(lambda _, key=key: running.pop(key, None))
                RUNNING.set(len(running))
        if running:
            await asyncio.wait(running.values())
    finally:
        keepalive.cancel()


async def touch_forever(running: dict) -> None:
    """Tells the queue "still working on these", so nobody takes them over. Must run well
    within ABANDONED_MS, or a slow task would look abandoned while it is still running."""
    while True:
        await asyncio.sleep(min(15, ABANDONED_MS / 4000))
        RUNNING.set(len(running))
        try:
            BACKLOG.set(await tasks.backlog(runtime.redis))
            if running:
                await runtime.redis.xclaim(QUEUE, GROUP, ME, 0, list(running), justid=True)
            for key in list(LOCKS.values()):
                await runtime.redis.pexpire(key, ABANDONED_MS)
        except (redis.RedisError, OSError):
            log("keepalive_failed", level=logging.WARNING)


# Removes the lock only if it is still ours: it may have expired and been taken since.
RELEASE = (
    "if redis.call('GET', KEYS[1]) == ARGV[1] then return redis.call('DEL', KEYS[1]) end return 0"
)
LOCKS: dict[str, str] = {}  # queue entry -> lock key, for the keepalive


async def handle(app, entry_id: str, fields: dict) -> None:
    job = json.loads(fields[b"job"])
    request_id.set(job["task"].replace("-", ""))  # one ID to follow the task in every log
    tries = await times_delivered(entry_id)
    # One run per task at a time, whatever happens to the queue: two runs on one memory
    # would interleave their steps. (The database allows one open task per conversation.)
    lock = f"lock:task:{job['task']}"
    if not await runtime.redis.set(lock, entry_id, nx=True, px=ABANDONED_MS):
        log("task_already_running", tries=tries)
        return  # whoever holds it confirms the entry when done
    LOCKS[entry_id] = lock
    try:
        if tries > MAX_TRIES:
            await give_up(app, job, "too_many_tries")
        else:
            await run(app, job, retry=tries > 1)
    except Exception:
        # Not confirmed: another try follows once this entry has been idle for a while.
        log("task_run_crashed", level=logging.ERROR, exc_info=True, tries=tries)
        FINISHED.labels("crashed").inc()
        return
    finally:
        LOCKS.pop(entry_id, None)
        await runtime.redis.eval(RELEASE, 1, lock, entry_id)
    await runtime.redis.xack(QUEUE, GROUP, entry_id)
    await runtime.redis.xdel(QUEUE, entry_id)


async def times_delivered(entry_id: str) -> int:
    pending = await runtime.redis.xpending_range(QUEUE, GROUP, min=entry_id, max=entry_id, count=1)
    return pending[0]["times_delivered"] if pending else 1


async def run(app, job: dict, retry: bool) -> None:
    store: Store = app.state.store
    task_id, user = job["task"], job["user"]
    try:
        task = task_from_token(identity, job["token"])
    except ApiError:
        await give_up(app, job, "expired")  # waited longer than the task token lives
        return

    async def emit(kind: str, data: dict) -> None:
        await publish(runtime.redis, task_id, kind, **data)

    async def cancelled() -> bool:
        return bool(await runtime.redis.exists(f"cancel:{task_id}"))

    graph, spec_ = app.state.graph, app.state.spec
    config = run_config(f"conv:{task.conversation}", spec_)
    context = RunContext(task=task, grant=job.get("grant"), emit=emit, cancelled=cancelled)

    if job["kind"] == "start":
        start = new_task_input(job["question"], task_id)
    else:
        start = Command(resume={"approved": bool(job.get("approved"))})
    if retry:
        # A worker died on this task. The checkpoint says how far it got.
        state = await graph.aget_state(config)
        if state.values.get("task") == task_id:
            if state.interrupts:
                if job["kind"] == "start":  # it had already parked for an approval
                    await park(app, task, interrupted({"__interrupt__": state.interrupts}))
                    return
            elif state.next:
                start = None  # carry on from the last step
            else:
                await finish(app, task, state.values, context)  # done, but never reported
                return

    if not await store.update(user, task_id, only_if=("queued", "running"), status="running"):
        return  # cancelled or replaced meanwhile
    await emit("working", {})
    try:
        async with asyncio.timeout(RUN_SECONDS):
            result = await graph.ainvoke(start, config, context=context, durability="sync")
    except TimeoutError:
        await give_up(app, job, "timeout")
        return
    if pending := interrupted(result):
        await park(app, task, pending)
    else:
        await finish(app, task, result, context)


async def park(app, task, pending: dict) -> None:
    """The agents need the person's yes. Check the proposal really comes from the tool
    that would act, show it, and free the worker: the task waits in the checkpoint."""
    try:
        claims = identity.verify(
            pending["proposal"], typ="proposal+jwt", audience="gateway", issuers={"orders-tools"}
        )
    except TokenError:
        await runtime.audit.record(
            "approval.forged", user=task.user, task=task.task, outcome="denied"
        )
        await give_up(app, {"task": task.task, "user": task.user}, "bad_proposal")
        return
    if (claims["sub"], claims["task"]) != (task.user, task.task):
        await give_up(app, {"task": task.task, "user": task.user}, "bad_proposal")
        return
    record = {**pending, "pid": claims["pid"]}
    await app.state.store.update(task.user, task.task, status="waiting_approval", pending=record)
    await publish(
        runtime.redis,
        task.task,
        "approval_needed",
        summary=pending["summary"],
        proposal=pending["proposal"],
        expires_at=pending.get("expires_at"),
    )
    FINISHED.labels("waiting_approval").inc()


async def finish(app, task, values: dict, context: RunContext) -> None:
    answer = await checked_answer(task, final_answer(values))
    outcome = values.get("outcome") or "answered"
    status = {"answered": "done", "cancelled": "cancelled"}.get(outcome, "failed")
    cost = (
        float(await runtime.redis.get(f"spend:task:{task.task}") or 0) / 1e6
    )  # all agents together
    await app.state.store.update(
        task.user, task.task, status=status, answer=answer, pending=None, cost_usd=cost
    )
    await publish(runtime.redis, task.task, "message", text=answer)
    await publish(runtime.redis, task.task, "done", status=status, cost_usd=round(cost, 6))
    await runtime.audit.record(
        "task.finished", user=task.user, task=task.task, outcome=outcome, cost_usd=cost
    )
    FINISHED.labels(status).inc()


async def checked_answer(task, text: str) -> str:
    """The last guardrail: what the customer will read."""
    try:
        verdict = (
            await runtime.guard.call(
                "POST",
                "/internal/check/output",
                json={"text": text, "system_prompt": app.state.spec.prompt},
                task=task,
            )
        ).json()
    except ApiError:
        return HUMAN  # unchecked text is not shown
    if verdict["action"] == "block":
        return "I'm sorry, I can't share that."
    for span in sorted(verdict["spans"], key=lambda s: s["start"], reverse=True):
        text = text[: span["start"]] + span["replacement"] + text[span["end"] :]
    return text


async def give_up(app, job: dict, why: str) -> None:
    open_ = ("queued", "running", "waiting_approval")
    if not await app.state.store.update(
        job["user"], job["task"], only_if=open_, status="failed", answer=HUMAN
    ):
        return  # it finished after all, or was cancelled
    await publish(runtime.redis, job["task"], "message", text=HUMAN)
    await publish(runtime.redis, job["task"], "done", status="failed", reason=why)
    await runtime.audit.record("task.failed", user=job["user"], task=job["task"], outcome=why)
    FINISHED.labels("failed").inc()
