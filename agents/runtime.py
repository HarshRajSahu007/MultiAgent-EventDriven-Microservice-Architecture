"""What every agent service needs: its identity, the model, the guardrails and the audit log.

The three agents are defined here in one place, so you can see side by side what each one
is allowed to do. Each list of tools is a hard limit, enforced in code (graph.py): an agent
cannot call a tool that is not on its list, whatever a prompt or a tool result says.
"""

from pathlib import Path

import redis.asyncio as redis

from agents.context import current
from agents.graph import AgentSpec
from agents.model import GatewayChat
from common.audit import Audit
from common.clients import ServiceClient
from common.config import env, secret
from common.identity import Identity
from common.web import ApiError

PROMPTS = Path(__file__).with_name("prompts")

# Our own descriptions of the tools, shown to the models. See tools.py for why.
HELP_TOOLS = {
    "search_articles": "Search Northwind's help-centre articles. Returns titles, IDs and short extracts.",
    "get_article": "Read one help-centre article in full, by its ID.",
}
ORDER_TOOLS = {
    "list_orders": "List this customer's recent orders.",
    "get_order": "Get one of this customer's orders by its number.",
    "request_refund": (
        "Ask for a refund of one of this customer's orders. Northwind's rules decide whether "
        "it is allowed and how much; the customer then approves it in the app."
    ),
}
LIMITS = {
    # max model calls per task, and the model route at the LLM gateway
    "lead": {"max_steps": 6, "route": "smart"},
    "help": {"max_steps": 4, "route": "fast"},
    "orders": {"max_steps": 6, "route": "fast"},
}


def spec(name: str, tools: list) -> AgentSpec:
    return AgentSpec(
        name=name,
        prompt=(PROMPTS / f"{name}.md").read_text(),
        tools=tools,
        max_steps=LIMITS[name]["max_steps"],
    )


class AgentRuntime:
    def __init__(self, identity: Identity):
        self.identity = identity
        self.redis = redis.from_url(secret("REDIS_URL", min_length=8), socket_timeout=3)
        self.audit = Audit(self.redis, identity.name)
        self.llm = ServiceClient(
            identity, service="llm-gateway", url=env("LLM_GATEWAY_URL"), timeout=120
        )
        self.guard = ServiceClient(
            identity, service="guardrails", url=env("GUARDRAILS_URL"), timeout=8
        )

    def model(self, agent: str) -> GatewayChat:
        return GatewayChat(client=self.llm, agent=agent, route=LIMITS[agent]["route"])

    async def screen(self, tool: str, text: str) -> tuple[str, str]:
        """Every tool result is checked before a model sees it. If the check cannot be
        made, the result is withheld: unchecked text never reaches a model."""
        try:
            reply = await self.guard.call(
                "POST",
                "/internal/check/tool-result",
                json={"tool": tool, "text": text[:32_000]},
                task=current().task,
            )
        except ApiError:
            return "withhold", ""
        verdict = reply.json()
        return verdict["action"], verdict["text"]

    async def close(self) -> None:
        await self.llm.close()
        await self.guard.close()
        await self.redis.aclose()
