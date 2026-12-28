"""One small adapter per AI provider. The rest of the project never sees the difference.

The agents speak the Anthropic Messages format: content blocks, with tool_use and
tool_result blocks for tools. An adapter for another provider translates to and from it.
Anything that goes wrong becomes a ProviderError, so the router needs no SDK knowledge.
"""

import asyncio
import json
from dataclasses import dataclass

import anthropic
import httpx

from common.config import env, secret
from services.llm_gateway import mock_agent


@dataclass(frozen=True)
class Usage:
    input_tokens: int
    output_tokens: int


@dataclass(frozen=True)
class Completion:
    content: list[dict]  # text and tool_use blocks
    stop_reason: str
    usage: Usage


class ProviderError(Exception):
    def __init__(self, reason: str, *, retry_same: bool, wait: float | None = None):
        super().__init__(reason)
        self.reason = reason
        self.retry_same = retry_same  # a hiccup: the same model may work right away
        self.wait = wait  # the provider told us how long to stay away

    @classmethod
    def from_status(cls, status: int, headers) -> "ProviderError":
        wait = headers.get("retry-after", "")
        return cls(
            f"http_{status}",
            retry_same=status >= 500,
            wait=float(wait) if wait.replace(".", "", 1).isdigit() else None,
        )


def verdict_schema(labels: list[str]) -> dict:
    """Forces the judge to answer {"label": "<one of the labels>"} and nothing else."""
    return {
        "type": "object",
        "properties": {"label": {"type": "string", "enum": labels}},
        "required": ["label"],
        "additionalProperties": False,
    }


class AnthropicProvider:
    def __init__(self, models: dict):
        self.models = models
        self.client = anthropic.AsyncAnthropic(
            api_key=secret("ANTHROPIC_API_KEY", min_length=20),
            base_url=env("ANTHROPIC_BASE_URL", "https://api.anthropic.com"),
            # router.py decides about retries. With two layers of three tries each, one
            # question could turn into nine paid calls.
            max_retries=0,
            timeout=90,
        )

    async def complete(self, model, system, messages, tools, max_tokens) -> Completion:
        settings = self.models[f"anthropic/{model}"]
        extra = {"tools": tools} if tools else {}
        if settings.get("can_skip_thinking"):
            extra["thinking"] = {"type": "disabled"}
        try:
            message = await self.client.messages.create(
                model=model,
                max_tokens=min(max_tokens, settings["max_output"]),
                system=system,
                messages=messages,
                output_config={"effort": settings["effort"]},
                # The system prompt and the tool list are the same on every call. Caching
                # them makes later calls in a task cheaper and faster.
                cache_control={"type": "ephemeral"},
                **extra,
            )
        except anthropic.APIStatusError as exc:
            raise ProviderError.from_status(exc.status_code, exc.response.headers) from exc
        except anthropic.APIError as exc:
            raise ProviderError("connection", retry_same=True) from exc
        used = message.usage
        cached = (used.cache_read_input_tokens or 0) + (used.cache_creation_input_tokens or 0)
        # Cached tokens are counted at the full price here: slightly too much, which is
        # the safe side for a budget.
        return Completion(
            [block.model_dump(exclude_none=True) for block in message.content],
            message.stop_reason or "end_turn",
            Usage(used.input_tokens + cached, used.output_tokens),
        )

    async def classify(self, model, system, text, labels) -> tuple[str | None, Usage]:
        extra = {}
        if self.models[f"anthropic/{model}"].get("can_skip_thinking"):
            extra["thinking"] = {"type": "disabled"}
        try:
            message = await self.client.messages.create(
                model=model,
                max_tokens=1024,
                system=system,
                messages=[{"role": "user", "content": text}],
                output_config={
                    "effort": "low",
                    "format": {"type": "json_schema", "schema": verdict_schema(labels)},
                },
                **extra,
            )
        except anthropic.APIStatusError as exc:
            raise ProviderError.from_status(exc.status_code, exc.response.headers) from exc
        except anthropic.APIError as exc:
            raise ProviderError("connection", retry_same=True) from exc
        usage = Usage(message.usage.input_tokens, message.usage.output_tokens)
        if message.stop_reason == "refusal":
            return "refused", usage
        answer = "".join(block.text for block in message.content if block.type == "text")
        return parse_label(answer), usage


class OpenAIProvider:
    def __init__(self, models: dict):
        self.models = models
        self.client = httpx.AsyncClient(
            base_url="https://api.openai.com/v1/",
            headers={"Authorization": f"Bearer {secret('OPENAI_API_KEY', min_length=20)}"},
            timeout=90,
        )

    async def close(self) -> None:
        await self.client.aclose()

    async def _request(self, body: dict) -> dict:
        try:
            response = await self.client.post("chat/completions", json=body)
            response.raise_for_status()
            return response.json()
        except httpx.HTTPStatusError as exc:
            raise ProviderError.from_status(exc.response.status_code, exc.response.headers) from exc
        except httpx.RequestError as exc:
            raise ProviderError("connection", retry_same=True) from exc
        except ValueError as exc:
            raise ProviderError("invalid_response", retry_same=False) from exc

    async def complete(self, model, system, messages, tools, max_tokens) -> Completion:
        body = {
            "model": model,
            "messages": [{"role": "system", "content": system}, *openai_messages(messages)],
            "max_completion_tokens": min(max_tokens, self.models[f"openai/{model}"]["max_output"]),
            "reasoning_effort": "none",
            "store": False,
        }
        if tools:
            body["tools"] = [
                {
                    "type": "function",
                    "function": {
                        "name": tool["name"],
                        "description": tool["description"],
                        "parameters": tool["input_schema"],
                    },
                }
                for tool in tools
            ]
        result = await self._request(body)
        try:
            choice = result["choices"][0]
            message = choice["message"]
            finish = choice["finish_reason"]
            usage = Usage(result["usage"]["prompt_tokens"], result["usage"]["completion_tokens"])
            if finish not in ("stop", "tool_calls"):
                raise ProviderError("incomplete_response", retry_same=False)
            if message.get("refusal"):
                raise ProviderError("refused", retry_same=False)
            content = []
            if message.get("content"):
                content.append({"type": "text", "text": message["content"]})
            for call in message.get("tool_calls") or []:
                args = json.loads(call["function"]["arguments"])
                if call["type"] != "function" or not isinstance(args, dict):
                    raise ValueError("invalid tool call")
                content.append(
                    {
                        "type": "tool_use",
                        "id": call["id"],
                        "name": call["function"]["name"],
                        "input": args,
                    }
                )
            if not content or (finish == "tool_calls") != any(
                block["type"] == "tool_use" for block in content
            ):
                raise ValueError("invalid completion")
            return Completion(content, "tool_use" if finish == "tool_calls" else "end_turn", usage)
        except (KeyError, IndexError, TypeError, ValueError) as exc:
            raise ProviderError("invalid_response", retry_same=False) from exc

    async def classify(self, model, system, text, labels) -> tuple[str | None, Usage]:
        schema = {
            **verdict_schema(labels),
            "additionalProperties": False,
        }
        result = await self._request(
            {
                "model": model,
                "messages": [
                    {"role": "system", "content": system},
                    {"role": "user", "content": text},
                ],
                "max_completion_tokens": 1024,
                "reasoning_effort": "none",
                "store": False,
                "response_format": {
                    "type": "json_schema",
                    "json_schema": {"name": "verdict", "strict": True, "schema": schema},
                },
            }
        )
        try:
            choice = result["choices"][0]
            usage = Usage(result["usage"]["prompt_tokens"], result["usage"]["completion_tokens"])
            if choice["finish_reason"] != "stop":
                raise ProviderError("incomplete_response", retry_same=False)
            if choice["message"].get("refusal"):
                return "refused", usage
            label = parse_label(choice["message"]["content"])
            return (label if label in labels else None), usage
        except (KeyError, IndexError, TypeError) as exc:
            raise ProviderError("invalid_response", retry_same=False) from exc


def openai_messages(messages: list[dict]) -> list[dict]:
    result = []
    for message in messages:
        blocks = message["content"]
        if message["role"] == "assistant":
            text = "".join(b["text"] for b in blocks if b["type"] == "text")
            calls = [
                {
                    "id": b["id"],
                    "type": "function",
                    "function": {"name": b["name"], "arguments": json.dumps(b["input"])},
                }
                for b in blocks
                if b["type"] == "tool_use"
            ]
            if any(b["type"] not in ("text", "tool_use") for b in blocks):
                raise ProviderError("unsupported_message", retry_same=False)
            turn = {"role": "assistant", "content": text or None}
            if calls:
                turn["tool_calls"] = calls
            result.append(turn)
        else:
            texts = []
            for block in blocks:
                if block["type"] == "tool_result":
                    result.append(
                        {
                            "role": "tool",
                            "tool_call_id": block["tool_use_id"],
                            "content": block["content"],
                        }
                    )
                elif block["type"] == "text":
                    texts.append(block["text"])
                else:
                    raise ProviderError("unsupported_message", retry_same=False)
            if texts:
                result.append({"role": "user", "content": "\n".join(texts)})
    return result


class MockProvider:
    """Pretends to be a model: see mock_agent.py. Some model names make it fail on purpose."""

    def __init__(self, models: dict):
        self.latency = int(env("MOCK_LATENCY_MS", "400")) / 1000

    async def complete(self, model, system, messages, tools, max_tokens) -> Completion:
        if model == "down":
            raise ProviderError("connection", retry_same=True)
        if model == "overloaded":
            raise ProviderError("http_429", retry_same=False, wait=30)
        if model == "silent":
            await asyncio.sleep(3600)
        await asyncio.sleep(self.latency)
        content = mock_agent.respond(system, messages, tools)
        size_in = len(system) + len(json.dumps(messages)) + len(json.dumps(tools))
        stop = "tool_use" if any(b["type"] == "tool_use" for b in content) else "end_turn"
        return Completion(
            content,
            stop,
            Usage(estimate_tokens(size_in), estimate_tokens(len(json.dumps(content)))),
        )

    async def classify(self, model, system, text, labels) -> tuple[str | None, Usage]:
        return None, Usage(0, 0)  # a mock has no opinion, so suspicious text stays blocked


def estimate_tokens(characters: int) -> int:
    """Used before a call, when the true number is not known yet. Current Claude models
    average about 2.5 characters per token on English text."""
    return round(characters / 2.5)


def parse_label(answer: str | None) -> str | None:
    try:
        return json.loads(answer or "")["label"]
    except (ValueError, KeyError, TypeError):
        return None
