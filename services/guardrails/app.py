"""Guardrails service: decides what may go in, what may come out, and what tool results a
model may read.

Three checks:
  input        the customer's question, before any agent sees it
  tool-result  everything a tool or another agent returns, before a model reads it
  output       the final answer, before the customer sees it

It stores nothing and cannot reach the database or the internet. It sees text before it is
redacted, so it should be the hardest service to carry data out of.
"""

from collections import Counter as Counts
from contextlib import asynccontextmanager
from pathlib import Path

import yaml
from fastapi import Depends
from prometheus_client import Counter, Histogram
from pydantic import BaseModel, Field

from common.clients import ServiceClient
from common.config import env
from common.identity import Identity, RequireTask, TaskContext
from common.web import ApiError, create_app
from services.guardrails import detectors
from services.guardrails.judge import Judge

POLICY = yaml.safe_load(
    Path(env("POLICY_FILE", str(Path(__file__).with_name("policy.yaml")))).read_text()
)
REDACT_INPUT, REDACT_OUTPUT = set(POLICY["input"]["redact"]), set(POLICY["output"]["redact"])
REVIEW_AT = POLICY["input"]["injection"]["review_at"]
BLOCK_AT = POLICY["input"]["injection"]["block_at"]
JUDGE_MODE = POLICY["judge"]["mode"]
WITHHOLD_AT = POLICY["tool_results"]["withhold_at"]
identity = Identity.from_environment()

DECISIONS = Counter("guard_decisions_total", "Decisions", ["stage", "action", "reason"])
FINDINGS = Counter("guard_findings_total", "Things removed from questions", ["category"])
# Look at this before you move review_at or block_at in the policy.
SUSPICION = Histogram(
    "guard_injection_score", "Suspicion per message", buckets=[0, 0.2, 0.4, 0.6, 0.8, 1]
)
TOOL_SUSPICION = Histogram(
    "guard_tool_result_score", "Suspicion per tool result", buckets=[0, 0.2, 0.4, 0.6, 0.7, 0.8, 1]
)


@asynccontextmanager
async def lifespan(app):
    client = ServiceClient(identity, service="llm-gateway", url=env("LLM_GATEWAY_URL"), timeout=8)
    app.state.judge = Judge(client, POLICY["judge"]["labels"])
    yield
    await client.close()


app = create_app("guardrails", lifespan=lifespan, max_body=256 * 1024)
from_lead = RequireTask(identity, "orchestrator")
from_agents = RequireTask(identity, "orchestrator", "help-agent", "orders-agent")


class InputCheck(BaseModel):
    text: str = Field(max_length=8000)


class ToolResultCheck(BaseModel):
    tool: str = Field(max_length=64)
    text: str = Field(max_length=32_000)


class OutputCheck(BaseModel):
    text: str = Field(max_length=32_000)
    system_prompt: str = Field(max_length=20_000)


@app.post("/internal/check/input")
async def check_input(body: InputCheck, task: TaskContext = Depends(from_lead)):
    text = detectors.remove_invisible(body.text)
    spans = detectors.find_private_data(text, REDACT_INPUT)
    clean = detectors.replace_numbered(text, spans)
    score, _ = detectors.injection_score(text)
    SUSPICION.observe(score)

    label = None
    suspicious = score >= REVIEW_AT
    if score < BLOCK_AT and (JUDGE_MODE == "all" or (JUDGE_MODE == "review" and suspicious)):
        label = await app.state.judge.label(clean)  # it only sees the redacted text
        if label is None and not suspicious:
            # The operator wants every message judged, so an unjudged one cannot pass.
            raise ApiError(503, "unavailable", "Safety checks are not available", 5)

    support = label == "self_harm" or detectors.may_need_support(text)
    reason = None
    if score >= BLOCK_AT or (suspicious and label is None):
        reason = "prompt_injection"
    elif label not in (None, "safe", "self_harm"):
        reason = label

    findings = dict(Counts(span.category for span in spans))
    for category, number in findings.items():
        FINDINGS.labels(category).inc(number)
    action = "block" if reason else "redact" if spans else "allow"
    DECISIONS.labels("input", action, reason or "none").inc()
    return {
        "action": action,
        "reason": reason,
        "text": None if reason else clean,
        "findings": findings,
        "support": support,
        "policy_version": POLICY["version"],
    }


@app.post("/internal/check/tool-result")
async def check_tool_result(body: ToolResultCheck, task: TaskContext = Depends(from_agents)):
    """Indirect prompt injection arrives here: instructions planted in an article, an
    order note, or another agent's answer. A suspicious result is withheld as a whole;
    an innocent one comes back with invisible characters removed, which are a favourite
    place to hide instructions that people cannot see but models read."""
    text = detectors.remove_invisible(body.text)
    score, rules = detectors.tool_result_score(body.text)
    TOOL_SUSPICION.observe(score)
    action = "withhold" if score >= WITHHOLD_AT else "allow"
    DECISIONS.labels(
        "tool_result", action, rules[0] if rules and action == "withhold" else "none"
    ).inc()
    return {
        "action": action,
        "text": "" if action == "withhold" else text,
        "score": score,
        "rules": rules,
        "policy_version": POLICY["version"],
    }


@app.post("/internal/check/output")
async def check_output(body: OutputCheck, task: TaskContext = Depends(from_lead)):
    """Returns positions and not new text; the caller replaces them."""
    if detectors.quotes(body.text, body.system_prompt):
        DECISIONS.labels("output", "block", "prompt_leak").inc()
        return {"action": "block", "reason": "prompt_leak", "spans": []}
    spans = detectors.find_private_data(body.text, REDACT_OUTPUT)
    DECISIONS.labels("output", "redact" if spans else "allow", "none").inc()
    return {
        "action": "redact" if spans else "allow",
        "reason": None,
        "spans": [
            {
                "start": s.start,
                "end": s.end,
                "category": s.category,
                "replacement": f"[{s.category.replace('_', ' ')} removed]",
            }
            for s in spans
        ],
    }
