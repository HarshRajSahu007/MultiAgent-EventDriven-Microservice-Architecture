"""orders-tools: an MCP server over the orders database. The only place that can refund.

Three layers stand between a fooled model and someone's money, and each one works without
the others:

1. Whose data: the person comes from the gateway's task token, never from the arguments.
   Postgres row-level security then hides every other person's orders, so even a bug in
   this file cannot read them.
2. Northwind's rules, in code: which orders can be refunded, how much, and how often.
   The amount is read from the order; the model cannot name one.
3. The customer's yes: the first call only returns a *signed proposal*, with a sentence
   written here, by code. The refund happens on a later call that carries the gateway's
   grant for exactly that proposal. A grant for another order, another amount, another
   task or another person does not fit, and one grant pays out at most once.
"""

import time
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from typing import Literal

import asyncpg
import redis.asyncio as redis
from mcp.server.fastmcp import Context
from prometheus_client import Counter
from pydantic import Field

from common.audit import Audit
from common.config import env, secret
from common.identity import (
    GRANT_HEADER,
    PROPOSAL_SECONDS,
    Identity,
    TaskContext,
    TokenError,
    proposal_id,
)
from common.mcp import RequireCallers, header, mcp_server, task_for
from common.web import create_app

REFUND_DAYS = 30  # refunds within this many days of delivery
SELF_SERVICE_LIMIT = 25_000  # cents; above this a person on the team decides
MAX_REFUNDS = 3  # per customer per 30 days, then a person looks at it
REFUSED = Counter("refunds_refused_total", "Refunds the tool would not make", ["why"])
DONE = Counter("refunds_total", "Refunds made")
Reason = Literal["damaged", "not_received", "wrong_item", "changed_mind", "other"]

identity = Identity.from_environment()
mcp = mcp_server("orders-tools")
db: asyncpg.Pool
audit: Audit


def money(cents: int) -> str:
    return f"${cents / 100:,.2f}"


def day(value: datetime | None) -> str | None:
    return value.date().isoformat() if value else None


def shown(order) -> dict:
    """What a tool may say about an order. Never the full card number: we do not have it."""
    return {
        "order_id": order["id"],
        "item": order["item"],
        "order_status": order["status"],
        "total": money(order["total_cents"]),
        "ordered_on": day(order["ordered_at"]),
        "delivered_on": day(order["delivered_at"]),
        "card": f"card ending {order['card_last4']}",
    }


@asynccontextmanager
async def as_customer(task: TaskContext):
    """A transaction in which Postgres shows only this person's rows."""
    async with db.acquire() as conn, conn.transaction():
        await conn.execute("SELECT set_config('app.user_id', $1, true)", task.user)
        if env("DEMO_ORDERS", "off") == "on":
            await demo_orders(conn, task.user)
        yield conn


@mcp.tool()
async def list_orders(ctx: Context = None) -> dict:
    """The customer's recent orders."""
    task = task_for(ctx, identity, "orders:read")
    async with as_customer(task) as conn:
        rows = await conn.fetch("SELECT * FROM orders.orders ORDER BY ordered_at DESC LIMIT 10")
    return {"orders": [shown(r) for r in rows]}


@mcp.tool()
async def get_order(order_id: int = Field(ge=1, le=99_999_999), ctx: Context = None) -> dict:
    """One of the customer's orders."""
    task = task_for(ctx, identity, "orders:read")
    async with as_customer(task) as conn:
        order = await conn.fetchrow("SELECT * FROM orders.orders WHERE id = $1", order_id)
    if order is None:
        # The same answer whether the order is someone else's or does not exist at all.
        return {"status": "not_found", "message": f"There is no order {order_id} on this account."}
    return shown(order)


@mcp.tool()
async def request_refund(
    order_id: int = Field(ge=1, le=99_999_999), reason: Reason = "other", ctx: Context = None
) -> dict:
    """Refund one order, if Northwind's rules allow it and the customer approves."""
    task = task_for(ctx, identity, "orders:refund")
    args = {"order_id": order_id, "reason": reason}
    pid = proposal_id(task.user, task.task, "request_refund", args)
    started = time.perf_counter()

    async with as_customer(task) as conn:
        done = await conn.fetchrow("SELECT * FROM orders.refunds WHERE proposal_id = $1", pid)
        if done:  # the same approved refund again: answer as before, pay nothing
            return refunded(order_id, done["amount_cents"], again=True)
        order = await conn.fetchrow(
            "SELECT * FROM orders.orders WHERE id = $1 FOR UPDATE", order_id
        )
        recent = await conn.fetchval(
            "SELECT count(*) FROM orders.refunds WHERE created_at > now() - interval '30 days'"
        )
        if refusal := check_rules(order, order_id, recent):
            REFUSED.labels(refusal["status"]).inc()
            await audit.record(
                "refund.refused",
                user=task.user,
                task=task.task,
                target="request_refund",
                outcome=refusal["status"],
                order_id=order_id,
            )
            return refusal
        amount = order["total_cents"]

        grant = header(ctx, GRANT_HEADER)
        if not grant:
            return await propose(task, pid, args, order, amount)
        if problem := check_grant(grant, task, pid, amount):
            REFUSED.labels("approval_invalid").inc()
            await audit.record(
                "refund.refused",
                user=task.user,
                task=task.task,
                target="request_refund",
                outcome="approval_invalid",
                why=problem,
            )
            return {
                "status": "approval_invalid",
                "message": "This approval does not match this refund. Nothing was done.",
            }

        await conn.execute(
            "INSERT INTO orders.refunds (proposal_id, order_id, user_id, amount_cents, reason, task_id)"
            " VALUES ($1, $2, $3, $4, $5, $6)",
            pid,
            order_id,
            task.user,
            amount,
            reason,
            task.task,
        )
        await conn.execute("UPDATE orders.orders SET status = 'refunded' WHERE id = $1", order_id)

    DONE.inc()
    await audit.record(
        "refund.executed",
        user=task.user,
        task=task.task,
        target="request_refund",
        latency_ms=(time.perf_counter() - started) * 1000,
        order_id=order_id,
        amount_cents=amount,
        proposal=pid,
    )
    return refunded(order_id, amount)


def check_rules(order, order_id: int, recent: int) -> dict | None:
    if order is None:
        return {"status": "not_found", "message": f"There is no order {order_id} on this account."}
    if order["status"] == "refunded":
        return {
            "status": "already_refunded",
            "message": f"Order {order_id} has already been refunded.",
        }
    if order["status"] != "delivered":
        return {
            "status": "not_eligible",
            "message": f"Order {order_id} is {order['status']}. Only delivered orders can be refunded; "
            "if it does not arrive, a person on our team can help.",
        }
    if order["delivered_at"] < datetime.now(UTC) - timedelta(days=REFUND_DAYS):
        return {
            "status": "not_eligible",
            "message": f"Order {order_id} was delivered more than {REFUND_DAYS} days ago, so it can no "
            "longer be refunded here. The warranty may still cover it.",
        }
    if order["total_cents"] > SELF_SERVICE_LIMIT or recent >= MAX_REFUNDS:
        return {
            "status": "needs_person",
            "message": f"A person on our team needs to look at this refund (order {order_id}). "
            "They will reply by email within one business day.",
        }
    return None


async def propose(task: TaskContext, pid: str, args: dict, order, amount: int) -> dict:
    # Written here, from the database: what the customer approves is what will happen.
    summary = (
        f"Refund {money(amount)} for order {order['id']} ({order['item']}) "
        f"to the card ending {order['card_last4']}."
    )
    expires = datetime.now(UTC) + timedelta(seconds=PROPOSAL_SECONDS)
    proposal = identity.sign(
        "proposal+jwt",
        "gateway",
        PROPOSAL_SECONDS,
        sub=task.user,
        task=task.task,
        pid=pid,
        act="request_refund",
        args=args,
        amount_cents=amount,
        summary=summary,
    )
    await audit.record(
        "refund.proposed",
        user=task.user,
        task=task.task,
        target="request_refund",
        order_id=order["id"],
        amount_cents=amount,
        proposal=pid,
    )
    return {
        "status": "needs_approval",
        "proposal": proposal,
        "summary": summary,
        "expires_at": expires.isoformat(),
    }


def check_grant(grant: str, task: TaskContext, pid: str, amount: int) -> str | None:
    """None if the grant fits this exact refund, else why not (for the audit log)."""
    try:
        claims = identity.verify(
            grant, typ="grant+jwt", audience="orders-tools", issuers={"gateway"}
        )
    except TokenError as exc:
        return f"bad grant: {exc}"
    if (claims["sub"], claims["task"]) != (task.user, task.task):
        return "grant is for another person or task"
    if claims.get("pid") != pid or claims.get("amount_cents") != amount:
        return "grant is for another refund"
    return None


def refunded(order_id: int, amount: int, again: bool = False) -> dict:
    return {
        "status": "refunded",
        "order_id": order_id,
        "amount": money(amount),
        "note": "The money goes back to the card used for the order. Banks usually show it within 5 to 10 business days.",
        **({"already": True} if again else {}),
    }


DEMO = [  # item, cents, status, days since ordered, days since delivered
    ("Wireless headphones", 5999, "delivered", 6, 3),
    ("Running shoes", 8900, "shipped", 2, None),
    ("Coffee grinder", 3450, "delivered", 52, 48),
    ("Laptop stand and dock", 32900, "delivered", 9, 5),
]


async def demo_orders(conn, user: str) -> None:
    """Development only: every new person gets the same few orders to talk about."""
    if await conn.fetchval("SELECT count(*) FROM orders.orders"):
        return
    now = datetime.now(UTC)
    for item, cents, status, ordered, delivered in DEMO:
        await conn.execute(
            "INSERT INTO orders.orders (id, user_id, item, total_cents, status, card_last4, ordered_at, delivered_at)"
            " VALUES (nextval('orders.order_numbers'), $1, $2, $3, $4, '4242', $5, $6)",
            user,
            item,
            cents,
            status,
            now - timedelta(days=ordered),
            now - timedelta(days=delivered) if delivered is not None else None,
        )


mcp_app = mcp.streamable_http_app()


@asynccontextmanager
async def lifespan(app):
    global db, audit
    db = await asyncpg.create_pool(secret("DATABASE_URL"), min_size=1, max_size=20)
    app.state.redis = redis.from_url(secret("REDIS_URL", min_length=8), socket_timeout=2)
    audit = Audit(app.state.redis, "orders-tools")
    async with mcp.session_manager.run():
        yield
    await db.close()
    await app.state.redis.aclose()


async def ready():
    await db.fetchval("SELECT 1")


app = create_app("orders-tools", lifespan=lifespan, ready=ready)
app.mount("/mcp", RequireCallers(mcp_app, identity, {"orders-agent"}))
