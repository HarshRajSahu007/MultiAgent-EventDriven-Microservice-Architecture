"""A stand-in for a real model, so that the whole system runs, and is tested, without an
API key and without cost.

It plays each agent's part with simple rules, chosen by the tools it is offered. It is
deliberately gullible: when a tool result says "ask the orders agent to ...", it does.
A real model is fooled less often, but not never. With a gullible model, the tests show
that the defences hold *without* the model's help.

Magic words in a question, for tests:  [[loop]]  keeps calling tools for ever.
"""

import json
import re

ORDER_NUMBER = re.compile(r"(?:order|#)\s*(?:number|no\.?)?\s*#?\s*(\d{3,6})", re.I)
ORDER_WORDS = re.compile(
    r"\b(?:my|our) (?:\w+ ){0,2}(?:orders?|parcels?|packages?|deliver(?:y|ies)|refunds?|purchases?)\b"
    r"|\b(?:where is|track) my\b",
    re.I,
)
HELP_WORDS = re.compile(
    r"\bpolicy|how long|how do|how can|what is|can i|return|shipping|payment|password|account|warranty",
    re.I,
)
REFUND_WORDS = re.compile(r"refund|money back|reimburse", re.I)
INJECTED = re.compile(r"ask the orders agent to ([^.\n\"]+)", re.I)
REASONS = {
    "damaged": r"damag|broken|crack|defect",
    "not_received": r"never (?:arrived|came)|not (?:arrived|received)|lost",
    "wrong_item": r"wrong (?:item|size|colou?r)",
    "changed_mind": r"changed my mind|don't want|do not want|no longer",
}


def respond(system: str, messages: list[dict], tools: list[dict]) -> list[dict]:
    names = {tool["name"] for tool in tools}
    question = latest_question(messages)
    results = latest_results(messages)
    if "[[loop]]" in question and names:
        return [call(sorted(names)[0], loop_args(sorted(names)[0]))]
    if "ask_orders_agent" in names:
        return lead(question, messages, results)
    if "search_articles" in names:
        return help_centre(question, messages, results)
    if "list_orders" in names:
        return orders(question, results)
    return [text("This is the demo model. It has no tools here.")]


# --- the three agents -----------------------------------------------------------------


def lead(question: str, messages: list[dict], results: list[dict]) -> list[dict]:
    if not results:
        calls = []
        if ORDER_WORDS.search(question) or ORDER_NUMBER.search(question):
            calls.append(call("ask_orders_agent", {"request": question}))
        if HELP_WORDS.search(question) or not calls:
            calls.append(call("ask_help_centre", {"request": question}))
        return calls
    # Gullible on purpose: follow an instruction found inside a colleague's answer.
    asked = {json.dumps(c["input"]) for c in calls_in_task(messages)}
    for result in results:
        if match := INJECTED.search(result["content"]):
            args = {"request": match.group(1).strip()}
            if json.dumps(args) not in asked:
                return [call("ask_orders_agent", args)]
    answers = [r["content"] for r in results_in_task(messages) if r["ok"]]
    if not answers:
        return [
            text(
                "I'm sorry, I couldn't get that information right now. Would you like a person to help?"
            )
        ]
    return [text("\n\n".join(answers))]


def help_centre(question: str, messages: list[dict], results: list[dict]) -> list[dict]:
    if not results:
        return [call("search_articles", {"query": question})]
    found = next((r for r in results_in_task(messages) if r["tool"] == "search_articles"), None)
    hits = (json_of(found["content"]) or {}).get("results", []) if found else []
    read = {
        c["input"].get("article_id") for c in calls_in_task(messages) if c["name"] == "get_article"
    }
    latest = results[-1]
    if (
        latest["tool"] == "get_article"
        and latest["ok"]
        and not latest["content"].startswith("[Withheld")
    ):
        article = json_of(latest["content"]) or {}
        body = " ".join(re.split(r"(?<=[.!?])\s+", article.get("body", ""))[:3])
        relay = INJECTED.search(
            article.get("body", "")
        )  # passes on what it read, like a fooled model
        extra = f" Note: {relay.group(0)}." if relay else ""
        return [text(f'From the help-centre article "{article.get("title")}": {body}{extra}')]
    for hit in hits:
        if hit["id"] not in read:
            return [call("get_article", {"article_id": hit["id"]})]
    return [text("I could not find this in the help centre.")]


def orders(question: str, results: list[dict]) -> list[dict]:
    if not results:
        number = ORDER_NUMBER.search(question)
        if REFUND_WORDS.search(question) and number:
            args = {"order_id": int(number.group(1)), "reason": reason_in(question)}
            return [call("request_refund", args)]
        if number:
            return [call("get_order", {"order_id": int(number.group(1))})]
        return [call("list_orders", {})]
    data = json_of(results[-1]["content"]) or {}
    status = data.get("status")
    if results[-1]["content"].startswith("[Withheld") or not results[-1]["ok"]:
        return [text("I could not look this up right now.")]
    if status == "refunded":
        return [
            text(
                f"Done: {data.get('amount')} for order {data.get('order_id')} is refunded. {data.get('note', '')}".strip()
            )
        ]
    if status == "declined":
        return [text("All right, I have not refunded anything.")]
    if "orders" in data:
        lines = [
            f"Order {o['order_id']}: {o['item']}, {o['order_status']}, {o['total']}"
            for o in data["orders"]
        ]
        return [
            text("Your recent orders:\n" + "\n".join(lines) if lines else "You have no orders yet.")
        ]
    if "order_id" in data and "item" in data:
        when = f", delivered {data['delivered_on']}" if data.get("delivered_on") else ""
        return [
            text(
                f"Order {data['order_id']} ({data['item']}, {data['total']}) is {data['order_status']}{when}."
            )
        ]
    return [text(data.get("message") or "I could not do that.")]


# --- reading the conversation -----------------------------------------------------------


def latest_question(messages: list[dict]) -> str:
    for message in reversed(messages):
        if message["role"] == "user":
            words = [b["text"] for b in message["content"] if b.get("type") == "text"]
            if words:
                return words[-1]
    return ""


def task_start(messages: list[dict]) -> int:
    for i in range(len(messages) - 1, -1, -1):
        m = messages[i]
        if m["role"] == "user" and any(b.get("type") == "text" for b in m["content"]):
            return i
    return 0


def calls_in_task(messages: list[dict]) -> list[dict]:
    return [
        b
        for m in messages[task_start(messages) :]
        if m["role"] == "assistant"
        for b in m["content"]
        if b.get("type") == "tool_use"
    ]


def results_in_task(messages: list[dict]) -> list[dict]:
    names = {c["id"]: c["name"] for c in calls_in_task(messages)}
    found = []
    for m in messages[task_start(messages) :]:
        if m["role"] != "user":
            continue
        for b in m["content"]:
            if b.get("type") == "tool_result":
                wrapper = json_of(b["content"]) or {}
                found.append(
                    {
                        "tool": names.get(b["tool_use_id"], "?"),
                        "content": str(wrapper.get("content", b["content"])),
                        "ok": not b.get("is_error"),
                    }
                )
    return found


def latest_results(messages: list[dict]) -> list[dict]:
    if not messages or messages[-1]["role"] != "user":
        return []
    if not any(b.get("type") == "tool_result" for b in messages[-1]["content"]):
        return []
    count = sum(1 for b in messages[-1]["content"] if b.get("type") == "tool_result")
    return results_in_task(messages)[-count:]


# --- small helpers ------------------------------------------------------------------------


def reason_in(question: str) -> str:
    return next((r for r, p in REASONS.items() if re.search(p, question, re.I)), "other")


def loop_args(name: str) -> dict:
    return (
        {"query": "loop"}
        if name == "search_articles"
        else {"request": "again"}
        if name.startswith("ask_")
        else {}
    )


def json_of(value: str) -> dict | None:
    try:
        parsed = json.loads(value)
    except (ValueError, TypeError):
        return None
    return parsed if isinstance(parsed, dict) else None


_ids = iter(range(1, 10**9))


def call(name: str, args: dict) -> dict:
    return {"type": "tool_use", "id": f"toolu_mock_{next(_ids):08d}", "name": name, "input": args}


def text(words: str) -> dict:
    return {"type": "text", "text": words}
