"""Tools as the agents see them, and the MCP tools they reach over the network.

Every tool, whether it calls an MCP server or another agent, answers with a ToolResult.
The graph (graph.py) then decides what the model gets to see.

Rules that hold for every tool, whatever the model asks:
  - Only tools on the agent's own list exist. If an MCP server starts offering a new
    tool tomorrow, no agent will use it until someone adds it to that list.
  - The descriptions the model reads are ours, not the server's. A tool server that is
    taken over cannot slip instructions into a description ("tool poisoning").
  - Arguments are checked against the tool's schema before anything is sent.
  - Each call has a time limit.
"""

import json
from contextvars import ContextVar
from dataclasses import dataclass, field
from typing import Protocol

import jsonschema
from langchain_core.tools import BaseTool
from langchain_mcp_adapters.client import MultiServerMCPClient

from agents.context import current
from common.identity import GRANT_HEADER, TASK_HEADER, Identity

# Set only while the one approved call runs, so a grant can never ride along on other calls.
APPROVED_GRANT: ContextVar[str | None] = ContextVar("approved_grant", default=None)


@dataclass
class ToolResult:
    text: str  # what the model will see, after screening
    data: dict | None = None  # the same, parsed, when the tool returned JSON
    error: bool = False
    # Set when the tool will only act after a person says yes:
    # {"proposal": <signed token>, "summary": "Refund $34.99 for order 1042...", "expires_at": ...}
    needs_approval: dict | None = None
    # What is needed to carry on after the answer (the other agent's task ID, for example).
    continuation: dict | None = None


class AgentTool(Protocol):
    name: str
    description: str
    schema: dict
    timeout: float

    async def run(
        self, args: dict, continuation: dict | None = None, decision: dict | None = None
    ) -> ToolResult: ...

    def spec(self) -> dict: ...


def check_arguments(tool: AgentTool, args: dict) -> str | None:
    """None if the arguments fit the schema, else a short reason for the model."""
    try:
        jsonschema.validate(args, tool.schema)
    except jsonschema.ValidationError as exc:
        return f"invalid arguments for {tool.name}: {exc.message[:200]}"
    return None


def parse_json(text: str) -> dict | None:
    try:
        value = json.loads(text)
    except ValueError:
        return None
    return value if isinstance(value, dict) else None


def as_approval(data: dict | None) -> dict | None:
    """Tools say "needs_approval" in a fixed shape. Only the tool can produce it, because
    only the tool can sign the proposal inside."""
    if data and data.get("status") == "needs_approval" and data.get("proposal"):
        return {k: data.get(k) for k in ("proposal", "summary", "expires_at")}
    return None


# --- MCP ---------------------------------------------------------------------------------


class SignedCalls:
    """An interceptor for langchain-mcp-adapters: adds this agent's credentials to each
    tool call. It runs for every call, so tokens are always fresh."""

    def __init__(self, identity: Identity, server: str):
        self.identity, self.server = identity, server

    async def __call__(self, request, handler):
        run = current()
        token = self.identity.call_token(self.server, run.task.user, run.task.task)
        headers = {**(request.headers or {}), "Authorization": f"Bearer {token}"}
        headers[TASK_HEADER] = run.task.token
        if grant := APPROVED_GRANT.get():
            headers[GRANT_HEADER] = grant
        return await handler(request.override(headers=headers))


@dataclass
class McpTool:
    name: str
    description: str
    schema: dict
    timeout: float
    tool: BaseTool = field(repr=False)

    def spec(self) -> dict:
        return {"name": self.name, "description": self.description, "input_schema": self.schema}

    async def run(self, args, continuation=None, decision=None) -> ToolResult:
        call = {"type": "tool_call", "id": "call", "name": self.name, "args": args}
        message = await self.tool.ainvoke(call)
        text = message.text if hasattr(message, "text") else str(message.content)
        data = parse_json(text)
        return ToolResult(text=text, data=data, needs_approval=as_approval(data))


async def load_mcp_tools(
    identity: Identity, server: str, url: str, wanted: dict[str, str], seconds: float = 15
) -> list[McpTool]:
    """Connects to one MCP server and keeps only the tools this agent may use.

    `wanted` maps tool names to our own descriptions. Listing needs a call token from us;
    calling a tool also needs the task token (see services/*_tools).
    """
    connection = {
        "transport": "streamable_http",
        "url": url,
        "timeout": seconds,
        "headers": {"Authorization": f"Bearer {identity.call_token(server)}"},
    }
    client = MultiServerMCPClient(
        {server: connection},
        tool_interceptors=[SignedCalls(identity, server)],
        handle_tool_errors=False,
    )
    offered = {tool.name: tool for tool in await client.get_tools(server_name=server)}
    missing = set(wanted) - set(offered)
    if missing:
        raise RuntimeError(f"{server} does not offer {sorted(missing)}")
    return [
        McpTool(name, description, schema_of(offered[name]), seconds, offered[name])
        for name, description in wanted.items()
    ]


def schema_of(tool: BaseTool) -> dict:
    schema = (
        tool.args_schema
        if isinstance(tool.args_schema, dict)
        else tool.get_input_schema().model_json_schema()
    )
    # No surprises: arguments the schema does not name are refused.
    return {**schema, "additionalProperties": False}
