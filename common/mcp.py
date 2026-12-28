"""What the MCP tool servers share: who may connect, and on whose behalf a call is made.

Connecting (and listing the tools) needs a call token from an allowed agent. Using a tool
also needs the gateway's task token, for the same person and task as the call token. A
tool takes the person from that token, so whatever the model writes into the arguments,
a tool can only ever touch the data of the person who asked.
"""

from mcp.server.fastmcp import Context, FastMCP
from mcp.server.transport_security import TransportSecuritySettings

from common.config import env
from common.identity import Identity, TaskContext, caller_from_headers, task_from_headers
from common.web import ApiError, error_response


def mcp_server(name: str) -> FastMCP:
    hosts = [h for h in env("MCP_ALLOWED_HOSTS", "").split(",") if h]
    return FastMCP(
        name,
        # Every call stands alone: any replica can answer it, and none keeps sessions.
        stateless_http=True,
        json_response=True,
        streamable_http_path="/",
        # Refuse requests for other host names (DNS rebinding).
        transport_security=TransportSecuritySettings(
            enable_dns_rebinding_protection=bool(hosts), allowed_hosts=hosts
        ),
    )


class RequireCallers:
    """ASGI middleware in front of the MCP app."""

    def __init__(self, app, identity: Identity, callers: set[str]):
        self.app, self.identity, self.callers = app, identity, callers

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        headers = {k.decode("latin-1"): v.decode("latin-1") for k, v in scope["headers"]}
        try:
            caller = caller_from_headers(self.identity, headers, self.callers)
        except ApiError as exc:
            return await error_response(exc.status, exc.code, exc.message)(scope, receive, send)
        scope.setdefault("state", {})["caller"] = caller
        return await self.app(scope, receive, send)


def task_for(ctx: Context, identity: Identity, scope: str) -> TaskContext:
    """The verified person and task for this tool call, with the scope it needs."""
    request = ctx.request_context.request
    task = task_from_headers(identity, request.headers, request.state.caller)
    task.require(scope)
    return task


def header(ctx: Context, name: str) -> str | None:
    return ctx.request_context.request.headers.get(name)
