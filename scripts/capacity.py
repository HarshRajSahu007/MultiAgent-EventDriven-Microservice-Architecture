"""How much of everything 100,000 customers need: pods, model calls, provider limits, money.

    python scripts/capacity.py                          # the defaults below
    python scripts/capacity.py --customers 100000 --questions 2 --route anthropic-economy

Every number marked MEASURED comes from scripts/loadtest.py (285 questions at 2 a second,
stand-in model, the same mix as the load test). Everything else is an assumption you
should replace with your own.
"""

import argparse
import math

# MEASURED: processor milliseconds per question, by service (plain processes, idle use removed).
CPU_MS = {
    "gateway": 10.0,
    "orchestrator": 11.1,
    "orchestrator-worker": 45.8,
    "help-agent": 40.7,
    "orders-agent": 37.0,
    "kb-tools": 15.6,
    "orders-tools": 8.7,
    "guardrails": 9.0,
    "llm-gateway": 14.4,
    "audit": 13.9,
}
DATABASE_MS = {"postgres": 16.9, "redis": 6.7}
# CPU request per pod, as in deploy/k8s/services.yaml.
REQUEST = {
    "gateway": 0.25,
    "orchestrator": 0.25,
    "orchestrator-worker": 0.5,
    "help-agent": 0.25,
    "orders-agent": 0.25,
    "kb-tools": 0.1,
    "orders-tools": 0.1,
    "guardrails": 0.25,
    "llm-gateway": 0.25,
    "audit": 0.2,
}
# MEASURED: model calls per question, and input tokens per call (prompt, tools, history).
# ASSUMED: output tokens per call. The stand-in writes less than a real model; the lead
# agent writes the final answer, and on the larger model it may also think first.
AGENTS = {
    "lead": {"calls": 2.00, "input": 1020, "output": 300},
    "help": {"calls": 1.76, "input": 981, "output": 150},
    "orders": {"calls": 1.31, "input": 1110, "output": 150},
}
# Dollars per million tokens (services/llm_gateway/models.yaml).
PRICES = {"haiku": (0.10, 0.50), "sonnet": (2.00, 10.00)}
ROUTES = {  # which model each agent uses
    "anthropic": {"lead": "sonnet", "help": "haiku", "orders": "haiku"},
    "anthropic-economy": {"lead": "haiku", "help": "haiku", "orders": "haiku"},
}
# Anthropic's published limits per model, per tier: requests, input tokens, output tokens
# per minute. Check yours in the Claude Console: they change, and can be raised on request.
TIERS = [
    ("Start", 4_000, 2_000_000, 400_000),
    ("Build", 10_000, 5_000_000, 1_000_000),
    ("Scale", 13_000, 10_000_000, 2_000_000),
]
TARGET = 0.6  # pods at most 60% busy, so a rush has room before the autoscaler reacts
WORKER_SLOTS, WORKER_TARGET = 40, 30  # tasks per worker pod, and where KEDA aims


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--customers", type=int, default=100_000)
    parser.add_argument("--questions", type=float, default=2.0, help="per customer per day")
    parser.add_argument("--peak", type=float, default=5.0, help="busiest minute / average")
    parser.add_argument(
        "--task-seconds",
        type=float,
        default=12.0,
        help="one question, start to answer, with a real model",
    )
    parser.add_argument("--route", choices=ROUTES, default="anthropic")
    args = parser.parse_args()

    per_day = args.customers * args.questions
    peak = per_day / 86_400 * args.peak
    print(
        f"{args.customers:,} customers x {args.questions:g} questions a day = {per_day:,.0f} questions a day"
    )
    print(f"busiest minute: {peak:.1f} questions a second ({args.peak:g} x the average)\n")

    print("Pods at the busiest minute (CPU at most 60% busy):")
    for service, ms in CPU_MS.items():
        cores = peak * ms / 1000
        pods = max(2, math.ceil(cores / (REQUEST[service] * TARGET)))
        note = ""
        if service == "orchestrator-worker":
            running = peak * args.task_seconds
            by_queue = math.ceil(running / WORKER_TARGET)
            pods = max(pods, by_queue)
            note = f"   <- {running:.0f} tasks running at once, {WORKER_TARGET} per pod"
        print(f"  {service:<20} {cores:5.2f} cores  {pods:>3} pods{note}")
    total = sum(CPU_MS.values())
    print(f"  {'all services':<20} {peak * total / 1000:5.2f} cores ({total:.0f} ms per question)")
    for name, ms in DATABASE_MS.items():
        print(f"  {name:<20} {peak * ms / 1000:5.2f} cores")

    route = ROUTES[args.route]
    print(f"\nModel calls ({args.route}: lead on {route['lead']}, specialists on {route['help']}):")
    by_model: dict[str, list[float]] = {}
    cost = 0.0
    for agent, a in AGENTS.items():
        model = route[agent]
        calls = peak * a["calls"] * 60
        load = by_model.setdefault(model, [0.0, 0.0, 0.0])
        load[0] += calls
        load[1] += calls * a["input"]
        load[2] += calls * a["output"]
        price_in, price_out = PRICES[model]
        cost += a["calls"] * (a["input"] * price_in + a["output"] * price_out) / 1e6
    for model, (rpm, itpm, otpm) in by_model.items():
        tier = next((t for t in TIERS if rpm <= t[1] and itpm <= t[2] and otpm <= t[3]), None)
        fits = (
            f"fits the {tier[0]} tier" if tier else "above the Scale tier: ask Anthropic for more"
        )
        print(
            f"  {model:<7} {rpm:7,.0f} requests, {itpm / 1e6:5.2f}M input and {otpm / 1e6:5.2f}M output tokens a minute: {fits}"
        )
    print(f"  {sum(a['calls'] for a in AGENTS.values()):.1f} model calls per question in all")

    print(
        f"\nMoney: ${cost:.4f} per question, ${cost * per_day:,.0f} a day, ${cost * per_day * 30:,.0f} a month"
    )
    print(
        "  (before prompt caching, which makes the repeated system prompts and tool lists cheaper)"
    )
    print(
        f"  per-task budget in the LLM gateway: $0.05, which is {0.05 / cost:.0f}x a normal question"
    )


if __name__ == "__main__":
    main()
