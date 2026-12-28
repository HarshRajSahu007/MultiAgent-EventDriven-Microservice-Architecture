"""The lead agent's tools are the other agents, reached over A2A (Agent2Agent protocol 1.0).

Why several agents, and not one agent holding every tool?
  - Least privilege. The help-centre agent can read articles and nothing else, so a
    poisoned article that fools it finds no refund tool to misuse. The lead agent cannot
    touch order data at all: it can only ask the orders agent.
  - Each team owns, deploys and scales its own agent.
  - Short, focused prompts are cheaper and make fewer mistakes.

Each question to another agent is an A2A task. When the orders agent needs the customer's
yes, its task goes to INPUT_REQUIRED with the signed proposal attached. The lead agent
holds that back (graph.py), the person is asked, and the answer goes to the *same* A2A task
as a new message. Any replica of the orders agent can pick it up, because tasks and agent
memory are kept outside the pods.

Before talking to an agent, the lead agent checks that its agent card is signed with that
agent's key from the trust bundle. A service that merely *claims* to be the orders agent
(a rogue agent, or a wrong address) is refused.
"""

import uuid
from dataclasses import dataclass, field

import httpx
import jwt
from a2a.client import ClientCallContext, ClientConfig, create_client
from a2a.helpers.proto_helpers import get_message_text, new_data_part, new_text_part
from a2a.types import Message, Role, SendMessageRequest, Task, TaskState
from a2a.utils.signing import create_signature_verifier
from google.protobuf.json_format import MessageToDict

from agents.context import current
from agents.tools import APPROVED_GRANT, ToolResult
from common.identity import GRANT_HEADER, TASK_HEADER, Identity

REQUEST_SCHEMA = {
    "type": "object",
    "properties": {
        "request": {
            "type": "string",
            "maxLength": 2000,
            "description": "What you need, in one or two plain sentences, with any order number.",
        }
    },
    "required": ["request"],
    "additionalProperties": False,
}


@dataclass
class AgentDelegate:
    name: str  # the tool name the lead model sees
    description: str
    agent: str  # the other agent's service name, as in the trust bundle
    url: str
    progress: str  # shown to the person while waiting
    timeout: float = 90
    schema: dict = field(default_factory=lambda: REQUEST_SCHEMA)
    client: object = field(default=None, repr=False)

    def spec(self) -> dict:
        return {"name": self.name, "description": self.description, "input_schema": self.schema}

    async def connect(self, identity: Identity, http: httpx.AsyncClient) -> None:
        """Fetches the agent card, checks its signature, and keeps a client for it."""
        self.identity = identity

        def key_for(kid: str | None, jku: str | None):
            if kid != self.agent or jku:  # only this agent's own key, never a key from a URL
                raise jwt.InvalidKeyError(f"card not signed by {self.agent}")
            raw = identity.public_keys[self.agent].public_bytes_raw()
            return jwt.PyJWK.from_dict(
                {"kty": "OKP", "crv": "Ed25519", "x": jwt.utils.base64url_encode(raw).decode()},
                algorithm="EdDSA",
            )

        self.client = await create_client(
            self.url,
            ClientConfig(streaming=False, httpx_client=http),
            signature_verifier=create_signature_verifier(key_for, ["EdDSA"]),
        )

    async def run(self, args, continuation=None, decision=None) -> ToolResult:
        run = current()
        message = Message(role=Role.ROLE_USER, message_id=uuid.uuid4().hex)
        if continuation:  # the customer's answer, for the task that asked
            message.task_id = continuation["task_id"]
            message.context_id = continuation["context_id"]
            message.parts.append(new_data_part(decision or {"approved": False}))
        else:
            message.context_id = run.task.task  # all delegations of one task share a context
            message.parts.append(new_text_part(args["request"]))

        token = self.identity.call_token(self.agent, run.task.user, run.task.task)
        headers = {"Authorization": f"Bearer {token}", TASK_HEADER: run.task.token}
        if grant := APPROVED_GRANT.get():
            headers[GRANT_HEADER] = grant
        context = ClientCallContext(service_parameters=headers, timeout=self.timeout)

        task = None
        async for response in self.client.send_message(
            SendMessageRequest(message=message), context=context
        ):
            if response.HasField("task"):
                task = response.task
        if task is None:
            return ToolResult(f"{self.agent} did not answer.", error=True)
        return outcome(self.agent, task)


def outcome(agent: str, task: Task) -> ToolResult:
    state = task.status.state
    if state == TaskState.TASK_STATE_COMPLETED:
        text = "\n".join(get_artifact_texts(task)) or "(no answer)"
        return ToolResult(text=text)
    if state == TaskState.TASK_STATE_INPUT_REQUIRED:
        data = next(
            (MessageToDict(p.data) for p in task.status.message.parts if p.HasField("data")), {}
        )
        if data.get("status") == "needs_approval" and data.get("proposal"):
            return ToolResult(
                text=data.get("summary", ""),
                needs_approval={k: data.get(k) for k in ("proposal", "summary", "expires_at")},
                continuation={"task_id": task.id, "context_id": task.context_id},
            )
        return ToolResult(f"{agent} asked: {get_message_text(task.status.message)}")
    reason = get_message_text(task.status.message) if task.status.HasField("message") else ""
    return ToolResult(f"{agent} could not do this. {reason}".strip(), error=True)


def get_artifact_texts(task: Task) -> list[str]:
    return [p.text for a in task.artifacts for p in a.parts if p.HasField("text")]
