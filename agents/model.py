"""The agents' chat model: a normal LangChain chat model that talks to our LLM gateway.

No agent holds an AI provider key or can reach the internet. Every model call goes
through the LLM gateway, which picks the model, falls back when one is down, and counts
the money against three limits: the whole service, the person, and this one task. A
looping agent therefore runs out of budget quickly, and cannot run up a bill.

Messages are sent in the Anthropic Messages format (content blocks), which the gateway
understands for every provider it supports.
"""

from typing import Any

from langchain_core.language_models import BaseChatModel
from langchain_core.messages import AIMessage, BaseMessage, HumanMessage, SystemMessage, ToolMessage
from langchain_core.outputs import ChatGeneration, ChatResult
from pydantic import ConfigDict, Field

from agents.context import current
from common.clients import ServiceClient


class GatewayChat(BaseChatModel):
    model_config = ConfigDict(arbitrary_types_allowed=True)

    client: Any = Field(exclude=True)  # a ServiceClient for the LLM gateway
    agent: str  # which agent is asking: the gateway may route agents to different models
    route: str = "fast"  # "fast" or "smart", see services/llm_gateway/models.yaml
    max_tokens: int = 1024

    @property
    def _llm_type(self) -> str:
        return "llm-gateway"

    def bind_tools(self, tools: list[dict], **kwargs):
        """Tools are given as {"name", "description", "input_schema"}."""
        return self.bind(tools=tools, **kwargs)

    def _generate(self, *args, **kwargs):
        raise NotImplementedError("Agents are asynchronous: use ainvoke")

    async def _agenerate(
        self, messages: list[BaseMessage], stop=None, run_manager=None, tools=None, **kwargs
    ) -> ChatResult:
        run = current()
        system, conversation = to_blocks(messages)
        body = {
            "agent": self.agent,
            "route": self.route,
            "system": system,
            "messages": conversation,
            "tools": tools or [],
            "max_tokens": self.max_tokens,
        }
        client: ServiceClient = self.client
        reply = (await client.call("POST", "/internal/complete", json=body, task=run.task)).json()
        run.spent_usd += reply["cost_usd"]
        message = from_blocks(reply["content"])
        message.usage_metadata = {
            "input_tokens": reply["input_tokens"],
            "output_tokens": reply["output_tokens"],
            "total_tokens": reply["input_tokens"] + reply["output_tokens"],
        }
        message.response_metadata = {
            "model": reply["model"],
            "stop_reason": reply["stop_reason"],
            "cost_usd": reply["cost_usd"],
        }
        return ChatResult(generations=[ChatGeneration(message=message)])


def to_blocks(messages: list[BaseMessage]) -> tuple[str, list[dict]]:
    """LangChain messages to (system, [{"role", "content": [blocks]}])."""
    system, out = [], []

    def add(role: str, blocks: list[dict]) -> None:
        # The API wants user and assistant turns to alternate, so merge neighbours.
        if out and out[-1]["role"] == role:
            out[-1]["content"].extend(blocks)
        else:
            out.append({"role": role, "content": blocks})

    for message in messages:
        if isinstance(message, SystemMessage):
            system.append(message.text)
        elif isinstance(message, HumanMessage):
            add("user", [{"type": "text", "text": message.text}])
        elif isinstance(message, ToolMessage):
            block = {"type": "tool_result", "tool_use_id": message.tool_call_id}
            block["content"] = message.text
            if message.status == "error":
                block["is_error"] = True
            add("user", [block])
        elif isinstance(message, AIMessage):
            if isinstance(message.content, list):
                # The model's own blocks, unchanged: thinking blocks must go back as they came.
                blocks = [b for b in message.content if isinstance(b, dict)]
            else:
                blocks = [{"type": "text", "text": message.content}] if message.content else []
                blocks += [
                    {"type": "tool_use", "id": c["id"], "name": c["name"], "input": c["args"]}
                    for c in message.tool_calls
                ]
            add("assistant", blocks)
    return "\n\n".join(system), out


def from_blocks(blocks: list[dict]) -> AIMessage:
    calls = [
        {"name": b["name"], "args": b["input"], "id": b["id"], "type": "tool_call"}
        for b in blocks
        if b.get("type") == "tool_use"
    ]
    return AIMessage(content=blocks, tool_calls=calls)


def text_of(message: BaseMessage) -> str:
    """The words of a message, without tool calls or thinking."""
    if isinstance(message.content, str):
        return message.content
    return "".join(
        b.get("text", "")
        for b in message.content
        if isinstance(b, dict) and b.get("type") == "text"
    )
