"""Things break: pods die, models go down, a service is missing. Nothing is lost or done twice."""

import asyncio
import signal

from tests.conftest import Reply
from tests.test_support import audit_of


async def wait_for(person, reply, kind: str, seconds: float = 20) -> None:
    async with asyncio.timeout(seconds):
        while not reply.of(kind):
            await person.follow(reply)


async def test_a_worker_that_dies_mid_task_is_replaced(new_person, stack):
    """Kill the worker while the lead agent waits for a slow model. Another worker takes the
    task over after a short silence and finishes it from the last checkpoint."""
    await stack.restart("llm_gateway", MOCK_LATENCY_MS="1500")
    try:
        ada = await new_person()
        started = await ada.start("How long does delivery take?")
        reply = Reply(started.json()["task_id"], started.json()["conversation_id"])
        async with ada.http.stream("GET", f"/v1/tasks/{reply.task_id}/events") as events:
            async for line in events.aiter_lines():
                if line.startswith("event: step"):
                    break  # the lead agent is at work
        stack.stop("worker", signal.SIGKILL)
        stack.start("worker")
        await stack.wait_ready(("worker", stack.ports["worker"]))
        async with asyncio.timeout(40):
            await ada.follow(reply)
    finally:
        await stack.restart("llm_gateway")
    assert reply.status == "done" and "3 to 5 business days" in reply.text
    assert len(reply.of("message")) == 1  # answered once, not twice
    steps = await audit_of(stack, reply.task_id)
    assert [a for _, a, _, _ in steps].count("task.finished") == 1


async def test_a_task_waiting_for_approval_survives_a_restart_of_the_orders_agent(
    new_person, stack
):
    """The orders agent's paused run lives in Postgres and its A2A task in Redis, not in the pod."""
    ada = await new_person()
    order = (await ada.orders())["Wireless headphones"]
    reply = await ada.ask(f"Refund order {order}, it arrived damaged")
    await stack.restart("orders_agent")
    await ada.approve(reply)
    assert reply.status == "done" and "refunded" in reply.text
    assert len(await stack.query("SELECT * FROM orders.refunds WHERE order_id = $1", order)) == 1


async def test_when_a_model_is_down_the_fallback_answers(new_person, stack):
    await stack.restart("llm_gateway", LLM_ROUTES="first_down")
    try:
        ada = await new_person()
        reply = await ada.ask("How long does delivery take?")
    finally:
        await stack.restart("llm_gateway")
    assert reply.status == "done" and "3 to 5 business days" in reply.text


async def test_when_every_model_is_down_the_person_is_told(new_person, stack):
    await stack.restart("llm_gateway", LLM_ROUTES="all_down")
    try:
        ada = await new_person()
        reply = await ada.ask("How long does delivery take?")
    finally:
        await stack.restart("llm_gateway")
    assert reply.status == "failed" and "something went wrong" in reply.text


async def test_when_a_specialist_is_down_the_lead_agent_says_so(new_person, stack):
    stack.stop("help_agent")
    try:
        ada = await new_person()
        reply = await ada.ask("How long does delivery take?")
    finally:
        stack.start("help_agent")
        await stack.wait_ready(("help_agent", stack.ports["help_agent"]))
    assert reply.status == "done" and "couldn't get that information" in reply.text
    steps = await audit_of(stack, reply.task_id)
    assert ("orchestrator", "tool.called", "ask_help_centre", "failed") in steps


async def test_without_guardrails_nothing_gets_through(new_person, stack):
    """Guardrails fail closed: no check, no task."""
    ada = await new_person()
    stack.stop("guardrails")
    try:
        response = await ada.start("How long does delivery take?")
    finally:
        stack.start("guardrails")
        await stack.wait_ready(("guardrails", stack.ports["guardrails"]))
    assert response.status_code == 503
