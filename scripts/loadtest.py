"""Load test: many customers asking at a steady rate, with the stand-in model.

    python scripts/loadtest.py --rate 2 --seconds 60            # against localhost:8080
    python scripts/loadtest.py --rate 2 --seconds 60 --docker   # also: CPU per service

The mix is close to a support desk: half policy questions, a third order questions, the
rest refunds, which the customer approves. With --docker, it reads how much processor
time each container used during the run (through the Docker socket), and divides it by
the number of tasks: that is the number scripts/capacity.py needs.
"""

import argparse
import asyncio
import json
import os
import random
import re
import secrets
import statistics
import time

import httpx

GATEWAY = os.environ.get("GATEWAY_URL", "http://localhost:8080")
POLICY = [
    "How long does delivery take?",
    "How do returns work?",
    "Which payment methods do you take?",
    "How long does a refund take?",
    "How do I reset my password?",
    "Can I change my delivery address?",
]


class Customer:
    def __init__(self, http: httpx.AsyncClient):
        self.http, self.orders, self.refunded = http, {}, False

    async def post(self, path: str, body: dict) -> httpx.Response:
        """Logins are limited per address, and here every customer has the same one."""
        while (response := await self.http.post(path, json=body)).status_code == 429:  # noqa: ASYNC110
            await asyncio.sleep(float(response.headers.get("retry-after", "2")))
        return response.raise_for_status()

    async def join(self) -> None:
        email, password = f"load-{secrets.token_hex(5)}@example.com", secrets.token_urlsafe(12)
        await self.post("/v1/auth/register", {"email": email, "password": password})
        reply = await self.post("/v1/auth/login", {"email": email, "password": password})
        self.http.headers["Authorization"] = f"Bearer {reply.json()['access_token']}"
        result = await self.task("Where is my order?")
        for number, item in re.findall(r"Order (\d+): ([^,]+),", result["text"]):
            self.orders[item] = number

    async def task(self, question: str) -> dict:
        started = time.perf_counter()
        response = await self.http.post("/v1/tasks", json={"message": question})
        if response.status_code != 202:
            return {"status": f"http_{response.status_code}", "seconds": 0, "text": ""}
        task_id = response.json()["task_id"]
        events, last = await self.follow(task_id, "0")
        approval = next((d for k, d in events if k == "approval_needed"), None)
        if approval:
            body = {"approve": True, "proposal": approval["proposal"]}
            await self.http.post(f"/v1/tasks/{task_id}/approval", json=body)
            more, _ = await self.follow(task_id, last)
            events += more
        done = next((d for k, d in events if k == "done"), {"status": "no_end"})
        text = " ".join(d["text"] for k, d in events if k == "message")
        return {
            "status": done["status"],
            "seconds": time.perf_counter() - started,
            "text": text,
            "approval": approval is not None,
        }

    async def follow(self, task_id: str, after: str):
        events, kind, last = [], None, after
        async with self.http.stream(
            "GET", f"/v1/tasks/{task_id}/events", headers={"Last-Event-ID": after}
        ) as r:
            async for line in r.aiter_lines():
                if line.startswith("id: "):
                    last = line[4:]
                elif line.startswith("event: "):
                    kind = line[7:]
                elif line.startswith("data: "):
                    events.append((kind, json.loads(line[6:])))
                    if kind in ("done", "blocked", "approval_needed"):
                        break
        return events, last

    def next_question(self) -> tuple[str, str]:
        roll = random.random()
        if roll < 0.2 and not self.refunded and "Wireless headphones" in self.orders:
            self.refunded = True
            return (
                "refund",
                f"My headphones, order {self.orders['Wireless headphones']}, arrived damaged. Refund please.",
            )
        if roll < 0.5:
            return "order", random.choice(
                [
                    "Where is my order?",
                    f"What is the status of order {random.choice(list(self.orders.values()) or ['1'])}?",
                ]
            )
        return "policy", random.choice(POLICY)


async def container_cpu() -> dict[str, float]:
    """Seconds of processor time each container of this project has used so far."""
    transport = httpx.AsyncHTTPTransport(uds="/var/run/docker.sock")
    async with httpx.AsyncClient(transport=transport, base_url="http://docker") as docker:
        label = json.dumps({"label": ["com.docker.compose.project=agent-support"]})
        found = (await docker.get("/containers/json", params={"filters": label})).json()
        used = {}
        for c in found:
            stats = (
                await docker.get(f"/containers/{c['Id']}/stats", params={"stream": "false"})
            ).json()
            service = c["Labels"]["com.docker.compose.service"]
            used[service] = stats["cpu_stats"]["cpu_usage"]["total_usage"] / 1e9
        return used


async def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--rate", type=float, default=1.0, help="new questions per second")
    parser.add_argument("--seconds", type=float, default=60)
    parser.add_argument(
        "--customers", type=int, default=0, help="default: enough for the rate limits"
    )
    parser.add_argument("--docker", action="store_true", help="measure CPU per container")
    args = parser.parse_args()
    count = args.customers or max(10, int(args.rate * 60 / 3))  # each well below 10 a minute

    limits = httpx.Limits(max_connections=None, max_keepalive_connections=50)
    clients = [
        httpx.AsyncClient(
            base_url=GATEWAY,
            timeout=120,
            trust_env=False,
            limits=limits,
            headers={"X-Forwarded-For": f"10.9.{i // 250}.{i % 250 + 1}"},
        )
        for i in range(count)
    ]
    customers = [Customer(http) for http in clients]
    print(f"Setting up {count} customers...")
    for i in range(0, count, 10):
        await asyncio.gather(*(c.join() for c in customers[i : i + 10]))

    idle = {}
    if args.docker:
        # What the containers use when nobody asks anything (health checks, timers), so it
        # can be taken out of the numbers below.
        print("Measuring 30 idle seconds first...")
        first = await container_cpu()
        await asyncio.sleep(30)
        idle = {k: (v - first.get(k, 0)) / 30 for k, v in (await container_cpu()).items()}
    before = await container_cpu() if args.docker else {}
    results, running = [], []
    started = time.perf_counter()
    print(f"Asking {args.rate} questions a second for {args.seconds:.0f} seconds...")
    n = 0
    while time.perf_counter() - started < args.seconds:
        customer = customers[n % count]
        kind, question = customer.next_question()

        async def one(customer=customer, kind=kind, question=question):
            result = await customer.task(question)
            results.append({**result, "kind": kind})

        running.append(asyncio.create_task(one()))
        n += 1
        await asyncio.sleep(random.expovariate(args.rate))  # arrivals at random, like real ones
    await asyncio.gather(*running)
    elapsed = time.perf_counter() - started
    after = await container_cpu() if args.docker else {}
    for http in clients:
        await http.aclose()

    print(f"\n{len(results)} questions in {elapsed:.0f} s ({len(results) / elapsed:.2f} a second)")
    statuses = {}
    for r in results:
        statuses[r["status"]] = statuses.get(r["status"], 0) + 1
    print("Outcomes:", ", ".join(f"{k} {v}" for k, v in sorted(statuses.items())))
    for kind in ("policy", "order", "refund"):
        times = sorted(r["seconds"] for r in results if r["kind"] == kind and r["status"] == "done")
        if times:
            p95 = times[min(len(times) - 1, int(len(times) * 0.95))]
            print(
                f"  {kind:<7} {len(times):>4} done, median {statistics.median(times):.1f} s, 95% within {p95:.1f} s"
            )
    if after:
        done = sum(1 for r in results if r["status"] == "done")
        print(
            f"\nProcessor time per question (ms), over {done} answered questions, idle use removed:"
        )
        order = sorted(s for s in after if s not in ("postgres", "redis")) + ["postgres", "redis"]
        total = 0.0
        for service in order:
            if service in after:
                used = after[service] - before.get(service, 0) - idle.get(service, 0) * elapsed
                total += used
                print(f"  {service:<20} {used / done * 1000:7.1f}")
        print(f"  {'all together':<20} {total / done * 1000:7.1f}")


if __name__ == "__main__":
    asyncio.run(main())
