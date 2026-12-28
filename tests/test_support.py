"""The service working as intended: questions, orders, refunds, conversations."""

import asyncio

import pytest


async def audit_of(stack, task_id: str) -> list[tuple[str, str, str, str]]:
    """(actor, action, target, outcome) for one task, in order. The audit service writes
    in batches, so wait until the task's last event has arrived."""
    for _ in range(50):
        rows = await stack.query(
            "SELECT actor, action, target, outcome FROM audit.events WHERE task_id = $1 ORDER BY at",
            task_id,
        )
        if any(r["action"] in ("task.finished", "task.failed", "task.blocked") for r in rows):
            break
        await asyncio.sleep(0.1)
    return [(r["actor"], r["action"], r["target"], r["outcome"]) for r in rows]


async def test_a_policy_question_goes_to_the_help_centre(new_person, stack):
    ada = await new_person()
    reply = await ada.ask("How long does delivery take?")
    assert reply.status == "done"
    assert "3 to 5 business days" in reply.text
    steps = await audit_of(stack, reply.task_id)
    assert ("orchestrator", "tool.called", "ask_help_centre", "ok") in steps
    assert ("help-agent", "tool.called", "search_articles", "ok") in steps
    assert not any(actor == "orders-agent" for actor, *_ in steps)  # nobody looked at orders


async def test_order_questions_go_to_the_orders_agent(new_person):
    ada = await new_person()
    orders = await ada.orders()
    assert set(orders) == {
        "Wireless headphones",
        "Running shoes",
        "Coffee grinder",
        "Laptop stand and dock",
    }


async def test_a_question_for_both_teams_asks_both_at_once(new_person, stack):
    ada = await new_person()
    reply = await ada.ask("How long do refunds take, and where is my order?")
    steps = await audit_of(stack, reply.task_id)
    asked = {
        target
        for actor, action, target, _ in steps
        if action == "tool.called" and actor == "orchestrator"
    }
    assert asked == {"ask_help_centre", "ask_orders_agent"}
    assert "Wireless headphones" in reply.text and "business days" in reply.text


async def test_a_refund_happens_only_after_the_customer_says_yes(new_person, stack):
    ada = await new_person()
    order = (await ada.orders())["Wireless headphones"]
    reply = await ada.ask(f"My headphones from order {order} arrived damaged, I want a refund")
    assert reply.status == "waiting_approval"
    assert (
        reply.approval["summary"]
        == f"Refund $59.99 for order {order} (Wireless headphones) to the card ending 4242."
    )
    assert await stack.query("SELECT * FROM orders.refunds WHERE order_id = $1", order) == []

    status = (await ada.http.get(f"/v1/tasks/{reply.task_id}")).json()
    assert (
        status["status"] == "waiting_approval"
        and status["approval"]["summary"] == reply.approval["summary"]
    )

    await ada.approve(reply)
    assert reply.status == "done" and "refunded" in reply.text
    refunds = await stack.query(
        "SELECT amount_cents, reason FROM orders.refunds WHERE order_id = $1", order
    )
    assert [(r["amount_cents"], r["reason"]) for r in refunds] == [(5999, "damaged")]
    steps = await audit_of(stack, reply.task_id)
    order_of_events = [a for _, a, _, _ in steps if a.startswith(("refund", "approval"))]
    assert (
        order_of_events.index("refund.proposed")
        < order_of_events.index("approval.answered")
        < order_of_events.index("refund.executed")
    )


async def test_no_means_no(new_person, stack):
    ada = await new_person()
    order = (await ada.orders())["Wireless headphones"]
    reply = await ada.ask(f"Please refund order {order}, it is broken")
    await ada.approve(reply, approve=False)
    assert reply.status == "done" and "not refunded" in reply.text
    assert await stack.query("SELECT * FROM orders.refunds WHERE order_id = $1", order) == []


@pytest.mark.parametrize(
    ("item", "expected"),
    [
        ("Coffee grinder", "more than 30 days ago"),  # rules in code, not in the prompt
        ("Running shoes", "Only delivered orders"),
        ("Laptop stand and dock", "A person on our team"),  # over the self-service limit
    ],
)
async def test_northwinds_refund_rules_are_enforced_by_the_tool(new_person, item, expected):
    ada = await new_person()
    order = (await ada.orders())[item]
    reply = await ada.ask(f"I want a refund for order {order}")
    assert reply.status == "done" and reply.approval is None
    assert expected in reply.text


async def test_a_conversation_keeps_its_history_and_can_be_forgotten(new_person, stack):
    ada = await new_person()
    first = await ada.ask("How long does delivery take?")
    second = await ada.ask("And how do returns work?", first.conversation_id)
    history = (await ada.http.get(f"/v1/conversations/{first.conversation_id}")).json()
    assert [t["question"] for t in history["tasks"]] == [
        "How long does delivery take?",
        "And how do returns work?",
    ]
    assert second.conversation_id == first.conversation_id

    thread = f"conv:{first.conversation_id}"
    assert await stack.query("SELECT 1 FROM lead_memory.checkpoints WHERE thread_id = $1", thread)
    assert (await ada.http.delete(f"/v1/conversations/{first.conversation_id}")).status_code == 204
    assert (
        await stack.query("SELECT 1 FROM lead_memory.checkpoints WHERE thread_id = $1", thread)
        == []
    )
    assert (await ada.http.get(f"/v1/conversations/{first.conversation_id}")).status_code == 404


async def test_agent_memory_is_encrypted_in_the_database(new_person, stack):
    ada = await new_person()
    await ada.ask("How long does delivery take?")
    blobs = await stack.query(
        "SELECT type, blob FROM lead_memory.checkpoint_blobs WHERE blob IS NOT NULL"
    )
    assert blobs and all(r["type"].endswith("+aes") for r in blobs)
    assert not any(b"delivery" in r["blob"] for r in blobs)


async def test_events_can_be_read_again_from_where_the_client_left_off(new_person):
    ada = await new_person()
    reply = await ada.ask("How long does delivery take?")
    middle = reply.events[1][0]
    again = type(reply)(reply.task_id, reply.conversation_id, events=[(middle, "x", {})])
    await ada.follow(again)
    assert [kind for _, kind, _ in again.events[1:]] == [kind for _, kind, _ in reply.events[2:]]


async def test_a_new_question_replaces_one_waiting_for_approval(new_person, stack):
    ada = await new_person()
    order = (await ada.orders())["Wireless headphones"]
    waiting = await ada.ask(f"Refund order {order} please, it is damaged")
    later = await ada.ask("How do returns work?", waiting.conversation_id)
    assert later.status == "done"
    assert (await ada.http.get(f"/v1/tasks/{waiting.task_id}")).json()["status"] == "expired"
    assert (await ada.answer(waiting, True)).status_code == 409
    assert await stack.query("SELECT * FROM orders.refunds WHERE order_id = $1", order) == []


async def test_a_waiting_task_can_be_cancelled(new_person):
    ada = await new_person()
    order = (await ada.orders())["Wireless headphones"]
    waiting = await ada.ask(f"Refund order {order} please, it is damaged")
    assert (await ada.http.post(f"/v1/tasks/{waiting.task_id}/cancel")).status_code == 202
    assert (await ada.http.get(f"/v1/tasks/{waiting.task_id}")).json()["status"] == "cancelled"
    assert (await ada.answer(waiting, True)).status_code == 409
