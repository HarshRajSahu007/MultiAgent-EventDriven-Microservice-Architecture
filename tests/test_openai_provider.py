import json

import httpx
import pytest

from scripts.demo import headphones_order
from services.llm_gateway.providers import OpenAIProvider, ProviderError, openai_messages


@pytest.fixture
async def provider(monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "test-key-not-a-real-secret")
    provider = OpenAIProvider({"openai/gpt-6-luna": {"max_output": 4096}})
    await provider.client.aclose()
    yield provider
    await provider.close()


async def test_tool_call_and_followup_are_translated(provider):
    requests = []
    responses = [
        {
            "choices": [
                {
                    "finish_reason": "tool_calls",
                    "message": {
                        "content": None,
                        "tool_calls": [
                            {
                                "id": "call_1",
                                "type": "function",
                                "function": {"name": "lookup", "arguments": '{"id": 7}'},
                            }
                        ],
                    },
                }
            ],
            "usage": {"prompt_tokens": 12, "completion_tokens": 4},
        },
        {
            "choices": [{"finish_reason": "stop", "message": {"content": "Found it."}}],
            "usage": {"prompt_tokens": 18, "completion_tokens": 3},
        },
    ]

    def handle(request):
        requests.append(json.loads(request.content))
        return httpx.Response(200, json=responses.pop(0))

    provider.client = httpx.AsyncClient(
        base_url="https://example.test/v1/", transport=httpx.MockTransport(handle)
    )
    tools = [{"name": "lookup", "description": "Look up", "input_schema": {"type": "object"}}]
    messages = [{"role": "user", "content": [{"type": "text", "text": "Find it"}]}]
    first = await provider.complete("gpt-6-luna", "System", messages, tools, 100)
    assert first.content == [
        {"type": "tool_use", "id": "call_1", "name": "lookup", "input": {"id": 7}}
    ]
    assert first.stop_reason == "tool_use"
    assert first.usage.input_tokens == 12
    assert requests[0]["reasoning_effort"] == "none"
    assert requests[0]["store"] is False
    assert requests[0]["tools"][0]["function"]["parameters"] == {"type": "object"}

    messages += [
        {"role": "assistant", "content": first.content},
        {
            "role": "user",
            "content": [{"type": "tool_result", "tool_use_id": "call_1", "content": "done"}],
        },
    ]
    second = await provider.complete("gpt-6-luna", "System", messages, tools, 100)
    assert second.content == [{"type": "text", "text": "Found it."}]
    assert requests[1]["messages"][-2]["tool_calls"][0]["id"] == "call_1"
    assert requests[1]["messages"][-1] == {
        "role": "tool",
        "tool_call_id": "call_1",
        "content": "done",
    }


async def test_classifier_uses_schema_and_rejects_unknown_labels(provider):
    def handle(request):
        body = json.loads(request.content)
        assert body["response_format"]["json_schema"]["schema"]["additionalProperties"] is False
        return httpx.Response(
            200,
            json={
                "choices": [{"finish_reason": "stop", "message": {"content": '{"label":"other"}'}}],
                "usage": {"prompt_tokens": 5, "completion_tokens": 2},
            },
        )

    provider.client = httpx.AsyncClient(
        base_url="https://example.test/v1/", transport=httpx.MockTransport(handle)
    )
    label, usage = await provider.classify("gpt-6-luna", "Classify", "text", ["allow", "block"])
    assert label is None
    assert usage.output_tokens == 2


@pytest.mark.parametrize("finish", ["length", "content_filter"])
async def test_incomplete_response_is_not_returned_as_an_answer(provider, finish):
    provider.client = httpx.AsyncClient(
        base_url="https://example.test/v1/",
        transport=httpx.MockTransport(
            lambda request: httpx.Response(
                200,
                json={
                    "choices": [{"finish_reason": finish, "message": {"content": "partial"}}],
                    "usage": {"prompt_tokens": 5, "completion_tokens": 2},
                },
            )
        ),
    )
    with pytest.raises(ProviderError, match="incomplete_response"):
        await provider.complete("gpt-6-luna", "System", [], [], 100)


async def test_rate_limit_is_reported_to_router(provider):
    provider.client = httpx.AsyncClient(
        base_url="https://example.test/v1/",
        transport=httpx.MockTransport(
            lambda request: httpx.Response(429, headers={"retry-after": "30"})
        ),
    )
    with pytest.raises(ProviderError) as error:
        await provider.complete("gpt-6-luna", "System", [], [], 100)
    assert error.value.reason == "http_429"
    assert error.value.wait == 30


async def test_malformed_tool_arguments_are_rejected(provider):
    provider.client = httpx.AsyncClient(
        base_url="https://example.test/v1/",
        transport=httpx.MockTransport(
            lambda request: httpx.Response(
                200,
                json={
                    "choices": [
                        {
                            "finish_reason": "tool_calls",
                            "message": {
                                "tool_calls": [
                                    {
                                        "id": "call_1",
                                        "type": "function",
                                        "function": {"name": "lookup", "arguments": "not json"},
                                    }
                                ]
                            },
                        }
                    ],
                    "usage": {"prompt_tokens": 5, "completion_tokens": 2},
                },
            )
        ),
    )
    with pytest.raises(ProviderError, match="invalid_response"):
        await provider.complete("gpt-6-luna", "System", [], [], 100)


def test_unknown_blocks_are_not_silently_discarded():
    with pytest.raises(ProviderError, match="unsupported_message"):
        openai_messages([{"role": "assistant", "content": [{"type": "thinking"}]}])


def test_demo_stops_with_a_useful_error_when_the_order_listing_fails():
    with pytest.raises(SystemExit, match="order listing did not include"):
        headphones_order([("message", {"text": "Something went wrong."})])
    assert headphones_order([("message", {"text": "Order 1234: Wireless headphones"})]) == "1234"
