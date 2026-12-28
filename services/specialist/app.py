"""A specialist agent: the help-centre agent or the orders agent, chosen by AGENT.

Both run the same code and the same LangGraph loop; they differ in their prompt, their
tools and their rights. Each is its own deployment, with its own identity, its own key,
its own network rules and its own database login (the help-centre agent has none).

    help    tools from kb-tools (read-only articles); no memory, because it never waits
    orders  tools from orders-tools; memory in Postgres, because it waits for approvals
"""

import asyncio
from contextlib import asynccontextmanager

from starlette.applications import Starlette
from starlette.routing import Mount

from agents.a2a_server import RedisTaskStore, RequireOrchestrator, a2a_routes, agent_card
from agents.graph import build
from agents.memory import open_memory
from agents.runtime import HELP_TOOLS, ORDER_TOOLS, AgentRuntime, spec
from agents.tools import load_mcp_tools
from common.config import env
from common.identity import Identity
from common.telemetry import log
from common.web import create_app

AGENT = env("AGENT")  # "help" or "orders"
PROFILES = {
    "help": {
        "server": "kb-tools",
        "url": "KB_TOOLS_URL",
        "tools": HELP_TOOLS,
        "memory": None,
        "description": "Answers questions about Northwind's policies from the help-centre articles.",
        "skills": [
            {
                "id": "help-centre",
                "name": "Help centre",
                "tags": ["policies", "shipping", "returns"],
                "description": "Policies, delivery, returns, payment and account questions.",
            }
        ],
    },
    "orders": {
        "server": "orders-tools",
        "url": "ORDERS_TOOLS_URL",
        "tools": ORDER_TOOLS,
        "memory": "orders_memory",
        "description": "Looks up the customer's orders and arranges refunds that the customer approves.",
        "skills": [
            {
                "id": "orders",
                "name": "Orders and refunds",
                "tags": ["orders", "refunds"],
                "description": "Order status, delivery and refunds for the logged-in customer.",
            }
        ],
    },
}[AGENT]

identity = Identity.from_environment()
runtime = AgentRuntime(identity)


async def connect_tools():
    """The tool server may still be starting: try for a minute before giving up."""
    for attempt in range(30):
        try:
            return await load_mcp_tools(
                identity, PROFILES["server"], env(PROFILES["url"]), PROFILES["tools"]
            )
        except Exception as exc:  # noqa: BLE001
            log(
                "tools_not_ready",
                server=PROFILES["server"],
                attempt=attempt,
                error=type(exc).__name__,
            )
            await asyncio.sleep(2)
    raise RuntimeError(f"{PROFILES['server']} is not reachable")


@asynccontextmanager
async def lifespan(app):
    tools = await connect_tools()
    memory, pool = (await open_memory(PROFILES["memory"])) if PROFILES["memory"] else (None, None)
    agent = spec(AGENT, tools)
    graph = build(agent, runtime.model(AGENT), runtime.screen, runtime.audit, memory)
    card = agent_card(
        identity,
        description=PROFILES["description"],
        url=env("PUBLIC_URL"),
        skills=PROFILES["skills"],
    )
    routes = a2a_routes(identity, graph, agent, RedisTaskStore(runtime.redis, identity.name), card)
    guarded = RequireOrchestrator(
        Starlette(routes=routes),
        identity,
        {"orchestrator"},
        open_paths={"/.well-known/agent-card.json"},
    )
    app.router.routes.append(Mount("/", app=guarded))
    app.state.ready = True
    yield
    if pool:
        await pool.close()
    await runtime.close()


async def ready():
    await runtime.redis.ping()


app = create_app(identity.name, lifespan=lifespan, ready=ready)
