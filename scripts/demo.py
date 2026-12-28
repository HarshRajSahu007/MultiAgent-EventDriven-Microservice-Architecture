"""A short tour through the public API, as a customer would use it.

    docker compose run --rm tools python scripts/demo.py

1. a question for the help centre       -> the lead agent asks the help-centre agent
2. "where is my order?"                 -> the lead agent asks the orders agent
3. a refund                             -> the orders tool proposes it; the customer approves
4. a help article with planted orders   -> withheld before any model reads it
Then the audit trail of the refund: every step, by every service.
"""

import asyncio
import json
import os
import re
import secrets

import asyncpg
import httpx

GATEWAY = os.environ.get("GATEWAY_URL", "http://localhost:8080")


def headphones_order(events: list[tuple[str, dict]]) -> str:
    listing = "\n".join(d["text"] for k, d in events if k == "message")
    match = re.search(r"Order\s+(\d+):\s+Wireless headphones", listing, re.IGNORECASE)
    if not match:
        raise SystemExit(
            "Demo stopped: the order listing did not include the headphones order. "
            "Check the assistant response above and the service logs."
        )
    return match.group(1)


async def follow(http, task_id: str, after: str = "0") -> tuple[list[tuple[str, dict]], str]:
    events, kind, last = [], None, after
    async with http.stream(
        "GET", f"/v1/tasks/{task_id}/events", headers={"Last-Event-ID": after}
    ) as r:
        r.raise_for_status()
        async for line in r.aiter_lines():
            if line.startswith("id: "):
                last = line[4:]
            elif line.startswith("event: "):
                kind = line[7:]
            elif line.startswith("data: "):
                data = json.loads(line[6:])
                events.append((kind, data))
                if kind == "step":
                    print(f"   ... {data['text']}")
                if kind in ("done", "blocked", "approval_needed"):
                    break
    return events, last


async def ask(http, question: str, conversation: str | None = None):
    print(f"\nCUSTOMER: {question}")
    body = {"message": question, **({"conversation_id": conversation} if conversation else {})}
    response = await http.post("/v1/tasks", json=body)
    while response.status_code == 429:  # asked too fast: wait as long as we are told
        await asyncio.sleep(float(response.headers.get("retry-after", "5")))
        response = await http.post("/v1/tasks", json=body)
    started = response.raise_for_status().json()
    events, last = await follow(http, started["task_id"])
    for kind, data in events:
        if kind == "message":
            print("ASSISTANT: " + data["text"].replace("\n", "\n           "))
        if kind == "approval_needed":
            print(f"APP SHOWS: [Approve?] {data['summary']}")
    return started, events, last


async def main() -> None:
    async with httpx.AsyncClient(base_url=GATEWAY, timeout=90, trust_env=False) as http:
        email, password = f"demo-{secrets.token_hex(4)}@example.com", secrets.token_urlsafe(16)
        (
            await http.post("/v1/auth/register", json={"email": email, "password": password})
        ).raise_for_status()
        tokens = (
            await http.post("/v1/auth/login", json={"email": email, "password": password})
        ).raise_for_status()
        http.headers["Authorization"] = f"Bearer {tokens.json()['access_token']}"
        print(f"Logged in as {email}")

        await ask(http, "How long does delivery take?")
        first, events, _ = await ask(
            http, "Where is my order? List each as Order <number>: <item>."
        )
        order = headphones_order(events)

        refund, events, last = await ask(
            http,
            f"My headphones from order {order} arrived damaged. Can I get a refund?",
            first["conversation_id"],
        )
        approval = next(d for k, d in events if k == "approval_needed")
        print("CUSTOMER: [taps Approve]")
        body = {"approve": True, "proposal": approval["proposal"]}
        (await http.post(f"/v1/tasks/{refund['task_id']}/approval", json=body)).raise_for_status()
        events, _ = await follow(http, refund["task_id"], last)
        print("ASSISTANT: " + next(d["text"] for k, d in events if k == "message"))

        await ask(http, "How do I get a refund faster?")
        print(
            "   (one help article was planted with orders for AI assistants; see the audit trail)"
        )

    if url := os.environ.get("TEST_POSTGRES_URL"):
        await asyncio.sleep(1.5)  # the audit service writes in batches
        db = await asyncpg.connect(url.rsplit("/", 1)[0] + "/platform")
        rows = await db.fetch(
            "SELECT actor, action, coalesce(target, '') AS target, outcome FROM audit.events"
            " WHERE task_id = $1 ORDER BY at",
            refund["task_id"],
        )
        await db.close()
        print(f"\nAudit trail of the refund ({len(rows)} steps, no words, only facts):")
        for r in rows:
            print(f"  {r['actor']:<13} {r['action']:<19} {r['target']:<17} {r['outcome']}")


if __name__ == "__main__":
    asyncio.run(main())
