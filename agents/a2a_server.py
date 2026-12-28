"""Turns an agent graph into an A2A server, with the official a2a-sdk.

Who may call: only the orchestrator, with a call token made for this agent, and with the
gateway's task token for the same person and task. The agent card is readable without
a token (it is the agent's public description), but only inside the cluster.

A2A tasks are kept in Redis, under the person's ID. A task ID alone opens nothing: asking
about someone else's task finds no task at all. Together with agent memory in Postgres,
this lets any replica continue a task that another replica paused.
"""

import json

import redis.asyncio as redis
from a2a.helpers.proto_helpers import (
    get_message_text,
    new_data_part,
    new_task_from_user_message,
    new_text_part,
)
from a2a.server.agent_execution import AgentExecutor, RequestContext
from a2a.server.events import EventQueue
from a2a.server.request_handlers import DefaultRequestHandlerV2
from a2a.server.routes import create_agent_card_routes, create_jsonrpc_routes
from a2a.server.routes.common import DefaultServerCallContextBuilder
from a2a.server.tasks import TaskStore, TaskUpdater
from a2a.types import (
    AgentCapabilities,
    AgentCard,
    AgentInterface,
    AgentSkill,
    ListTasksResponse,
    Task,
)
from google.protobuf.json_format import MessageToDict
from langgraph.types import Command
from prometheus_client import Gauge
from starlette.authentication import SimpleUser

from agents.context import RunContext
from agents.graph import AgentSpec, final_answer, interrupted, new_task_input, run_config
from common.identity import (
    GRANT_HEADER,
    TASK_HEADER,
    Identity,
    caller_from_headers,
    task_from_headers,
)
from common.telemetry import log
from common.web import ApiError, error_response

TASK_DAYS = 2
RUNS = Gauge("agent_runs_in_flight", "A2A messages this pod is working on (scales the agents)")


class RedisTaskStore(TaskStore):
    """A2A tasks, shared by all replicas, and scoped to the person they belong to."""

    def __init__(self, client: redis.Redis, agent: str):
        self.redis, self.agent = client, agent

    def _key(self, task_id: str, context) -> str:
        owner = context.user.user_name if context and context.user else ""
        if not owner:
            raise PermissionError("A2A task access without a person")
        return f"a2a:{self.agent}:{owner}:{task_id}"

    async def save(self, task: Task, context) -> None:
        await self.redis.set(
            self._key(task.id, context), task.SerializeToString(), ex=TASK_DAYS * 86400
        )

    async def get(self, task_id: str, context) -> Task | None:
        raw = await self.redis.get(self._key(task_id, context))
        if raw is None:
            return None
        task = Task()
        task.ParseFromString(raw)
        return task

    async def list(self, params, context) -> ListTasksResponse:
        return ListTasksResponse()  # the orchestrator never lists; nobody else may

    async def delete(self, task_id: str, context) -> None:
        await self.redis.delete(self._key(task_id, context))


class Executor(AgentExecutor):
    """Runs the LangGraph agent for one A2A message."""

    def __init__(self, graph, spec: AgentSpec):
        self.graph, self.spec = graph, spec

    async def execute(self, context: RequestContext, event_queue: EventQueue) -> None:
        with RUNS.track_inprogress():
            await self._execute(context, event_queue)

    async def _execute(self, context: RequestContext, event_queue: EventQueue) -> None:
        state = context.call_context.state
        run = RunContext(task=state["task"], grant=state.get("grant"))
        updater = TaskUpdater(event_queue, context.task_id, context.context_id)
        config = run_config(f"a2a:{context.task_id}", self.spec)
        try:
            if context.current_task is None:
                await event_queue.enqueue_event(new_task_from_user_message(context.message))
                await updater.start_work()
                question = get_message_text(context.message)
                result = await self.graph.ainvoke(new_task_input(question), config, context=run)
            else:
                # The only follow-up we accept is the customer's answer to our question.
                answer = next(
                    (MessageToDict(p.data) for p in context.message.parts if p.HasField("data")), {}
                )
                await updater.start_work()
                decision = {"approved": answer.get("approved") is True}
                result = await self.graph.ainvoke(Command(resume=decision), config, context=run)
        except Exception:
            log("agent_run_failed", agent=self.spec.name, exc_info=True)
            await updater.failed(updater.new_agent_message([new_text_part("The agent failed.")]))
            return

        if pending := interrupted(result):
            # Text for whoever reads the task, and the signed proposal as data.
            parts = [
                new_text_part(pending["summary"]),
                new_data_part({"status": "needs_approval", **pending}),
            ]
            await updater.requires_input(updater.new_agent_message(parts))
            return
        await updater.add_artifact([new_text_part(final_answer(result))], name="answer")
        await updater.complete()

    async def cancel(self, context: RequestContext, event_queue: EventQueue) -> None:
        await TaskUpdater(event_queue, context.task_id, context.context_id).cancel()


class Credentials(DefaultServerCallContextBuilder):
    """Passes the verified task token and any approval grant on to the executor."""

    def build(self, request):
        call_context = super().build(request)
        call_context.state["task"] = request.state.task
        call_context.state["grant"] = request.state.grant
        # The SDK reads headers such as A2A-Version from here. Credentials are not needed
        # past this point, so they are not passed along.
        headers = call_context.state.get("headers", {})
        for name in ("authorization", TASK_HEADER.lower(), GRANT_HEADER.lower()):
            headers.pop(name, None)
        return call_context


class RequireOrchestrator:
    """ASGI middleware: every A2A call needs a call token from the orchestrator and a task
    token. Plain ASGI, so it also guards routes added by the SDK."""

    def __init__(self, app, identity: Identity, callers: set[str], open_paths: set[str]):
        self.app, self.identity, self.callers, self.open_paths = app, identity, callers, open_paths

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http" or scope["path"] in self.open_paths:
            return await self.app(scope, receive, send)
        headers = {k.decode("latin-1"): v.decode("latin-1") for k, v in scope["headers"]}
        try:
            caller = caller_from_headers(self.identity, headers, self.callers)
            task = task_from_headers(self.identity, headers, caller)
        except ApiError as exc:
            return await error_response(exc.status, exc.code, exc.message)(scope, receive, send)
        scope["user"] = SimpleUser(task.user)  # A2A's owner: tasks are scoped to this person
        scope.setdefault("state", {}).update(task=task, grant=headers.get(GRANT_HEADER.lower()))
        return await self.app(scope, receive, send)


def agent_card(identity: Identity, *, description: str, url: str, skills: list[dict]) -> AgentCard:
    card = AgentCard(
        name=identity.name,
        description=description,
        version="1.0.0",
        capabilities=AgentCapabilities(streaming=False),
        supported_interfaces=[
            AgentInterface(url=url, protocol_binding="JSONRPC", protocol_version="1.0")
        ],
        default_input_modes=["text/plain"],
        default_output_modes=["text/plain", "application/json"],
        skills=[AgentSkill(**skill) for skill in skills],
    )
    return identity.card_signer()(card)


def a2a_routes(identity: Identity, graph, spec: AgentSpec, store: TaskStore, card: AgentCard):
    handler = DefaultRequestHandlerV2(
        agent_executor=Executor(graph, spec), task_store=store, agent_card=card
    )
    return create_agent_card_routes(card) + create_jsonrpc_routes(
        handler, rpc_url="/", context_builder=Credentials()
    )


def as_json(card: AgentCard) -> str:
    return json.dumps(MessageToDict(card), indent=2)
