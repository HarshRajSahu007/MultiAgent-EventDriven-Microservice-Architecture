"""Talking to services directly, past the gateway, the way a compromised pod could.

Uses the official MCP and A2A client libraries, so these tests also show that the
services speak the standard protocols.
"""

import json
import uuid

import httpx
from a2a.client import ClientCallContext, ClientConfig, create_client
from a2a.helpers.proto_helpers import new_text_part
from a2a.types import Message, Role, SendMessageRequest
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client

from common.identity import GRANT_HEADER, TASK_AUDIENCE, TASK_HEADER, Identity, proposal_id

SCOPES = "kb:read orders:read orders:refund"


def task_token(
    gateway: Identity, user: str, task: str | None = None, scope: str = SCOPES
) -> tuple[str, str]:
    """A task token as the gateway would issue it. Returns (token, task id)."""
    task = task or str(uuid.uuid4())
    token = gateway.sign(
        "task+jwt",
        TASK_AUDIENCE,
        600,
        sub=user,
        task=task,
        conv=str(uuid.uuid4()),
        scope=scope,
        tier="free",
    )
    return token, task


def headers(caller: Identity, audience: str, user=None, task=None, token=None, grant=None) -> dict:
    found = {"Authorization": f"Bearer {caller.call_token(audience, user, task)}"}
    if token:
        found[TASK_HEADER] = token
    if grant:
        found[GRANT_HEADER] = grant
    return found


async def mcp_call(url: str, sent: dict, tool: str, args: dict) -> dict:
    """Calls one MCP tool with the official client. Returns the parsed result."""
    async with (
        httpx.AsyncClient(headers=sent, timeout=30, trust_env=False) as http,
        streamable_http_client(url, http_client=http) as (read, write, _),
        ClientSession(read, write) as session,
    ):
        await session.initialize()
        result = await session.call_tool(tool, args)
    text = result.content[0].text if result.content else ""
    if result.isError:
        return {"error": text}
    return json.loads(text)


async def mcp_tools(url: str, sent: dict) -> list[str]:
    async with (
        httpx.AsyncClient(headers=sent, timeout=30, trust_env=False) as http,
        streamable_http_client(url, http_client=http) as (read, write, _),
        ClientSession(read, write) as session,
    ):
        await session.initialize()
        return [tool.name for tool in (await session.list_tools()).tools]


async def a2a_ask(url: str, sent: dict, text: str):
    """Sends one message to an agent with the official A2A client. Returns the task."""
    async with httpx.AsyncClient(timeout=60, trust_env=False) as http:
        client = await create_client(url, ClientConfig(streaming=False, httpx_client=http))
        message = Message(
            role=Role.ROLE_USER, message_id=uuid.uuid4().hex, parts=[new_text_part(text)]
        )
        context = ClientCallContext(service_parameters=sent, timeout=60)
        task = None
        async for response in client.send_message(
            SendMessageRequest(message=message), context=context
        ):
            if response.HasField("task"):
                task = response.task
        return task


def grant_for(
    gateway: Identity,
    user: str,
    task: str,
    order_id: int,
    amount_cents: int,
    reason: str = "damaged",
    signer: Identity | None = None,
) -> str:
    """An approval grant for one refund, signed by the gateway (or by `signer`, to forge one)."""
    pid = proposal_id(user, task, "request_refund", {"order_id": order_id, "reason": reason})
    return (signer or gateway).sign(
        "grant+jwt",
        "orders-tools",
        300,
        sub=user,
        task=task,
        pid=pid,
        act="request_refund",
        amount_cents=amount_cents,
    )
