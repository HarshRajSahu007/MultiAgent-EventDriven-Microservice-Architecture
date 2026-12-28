"""LLM gateway: the only service that talks to AI providers, holds their API keys, or can
reach the internet.

Agents hold no provider key, so an agent that is fooled or broken into cannot call a model
on its own account, cannot send data to the internet, and cannot spend more than its task's
budget. Every call is counted per model and per agent.
"""

from contextlib import asynccontextmanager
from pathlib import Path
from typing import Literal

import redis.asyncio as redis
import yaml
from fastapi import Depends, Request
from pydantic import BaseModel, Field

from common.config import env, secret
from common.identity import (
    Caller,
    Identity,
    RequireCaller,
    TaskContext,
    caller_from_headers,
    task_from_headers,
)
from common.web import ApiError, create_app
from services.llm_gateway.budget import Budget
from services.llm_gateway.providers import AnthropicProvider, MockProvider, OpenAIProvider
from services.llm_gateway.router import Router

PROVIDERS = {"anthropic": AnthropicProvider, "mock": MockProvider, "openai": OpenAIProvider}
CONFIG = yaml.safe_load(
    Path(env("MODELS_FILE", str(Path(__file__).with_name("models.yaml")))).read_text()
)
ROUTES = CONFIG["routes"][env("LLM_ROUTES", "mock")]
AGENTS = {"orchestrator": "lead", "help-agent": "help", "orders-agent": "orders"}
MAX_CALLS = int(env("MAX_CALLS", "400"))  # calls in flight per pod; past this, say "busy"
identity = Identity.from_environment()


@asynccontextmanager
async def lifespan(app):
    app.state.redis = redis.from_url(secret("REDIS_URL", min_length=8), socket_timeout=2)
    budget = Budget(
        app.state.redis,
        # The total is what protects the bill. The limit per person keeps a few people
        # from using up everybody's share; the limit per task stops a runaway agent.
        total_usd=float(env("DAILY_LIMIT_USD", "1000")),
        per_person_usd={
            "free": float(env("FREE_DAILY_USD", "0.10")),
            "pro": float(env("PRO_DAILY_USD", "2.0")),
        },
        per_task_usd=float(env("TASK_LIMIT_USD", "0.05")),
    )
    # Only start the providers that the routes use, so a mock setup needs no API key.
    wanted = {model.split("/")[0] for route in ROUTES.values() for model in route}
    providers = {name: PROVIDERS[name](CONFIG["models"]) for name in wanted}
    app.state.router = Router(ROUTES, CONFIG["models"], providers, budget)
    app.state.in_flight = 0
    yield
    if "openai" in providers:
        await providers["openai"].close()
    await app.state.redis.aclose()


async def ready():
    await app.state.redis.ping()


app = create_app("llm-gateway", lifespan=lifespan, ready=ready, max_body=512 * 1024)
from_guardrails = RequireCaller(identity, "guardrails")


class CompleteRequest(BaseModel):
    agent: Literal["lead", "help", "orders"]
    route: Literal["fast", "smart"]
    system: str = Field(max_length=20_000)
    messages: list[dict] = Field(min_length=1, max_length=200)
    tools: list[dict] = Field(default=[], max_length=20)
    max_tokens: int = Field(default=1024, ge=16, le=4096)


class ClassifyRequest(BaseModel):
    system: str
    text: str
    labels: list[str] = Field(min_length=2, max_length=20)


async def from_agents(request: Request) -> tuple[Caller, TaskContext]:
    caller = caller_from_headers(identity, request.headers, set(AGENTS))
    return caller, task_from_headers(identity, request.headers, caller)


@app.post("/internal/complete")
async def complete(body: CompleteRequest, who: tuple[Caller, TaskContext] = Depends(from_agents)):
    """One model call for one agent, paid from that person's and that task's budget.
    The caller's own identity decides which agent it speaks for: the help-centre agent
    cannot ask for the lead agent's larger model."""
    caller, task = who
    if AGENTS[caller.service] != body.agent:
        raise ApiError(403, "wrong_agent", "A service may only call as its own agent")
    if app.state.in_flight >= MAX_CALLS:
        raise ApiError(503, "busy", "We are very busy. Please try again.", 2)
    app.state.in_flight += 1
    try:
        return await app.state.router.complete(
            task, body.agent, body.route, body.system, body.messages, body.tools, body.max_tokens
        )
    finally:
        app.state.in_flight -= 1


@app.post("/internal/classify")
async def classify(body: ClassifyRequest, _: Caller = Depends(from_guardrails)):
    return {"label": await app.state.router.classify(body.system, body.text, body.labels)}
