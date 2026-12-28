import json
import os
import secrets
from dataclasses import dataclass, field

import httpx
import pytest
import pytest_asyncio
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from hypothesis import settings

from common.identity import Identity
from tests.stack import Stack

settings.register_profile("no-files", database=None)
settings.load_profile("no-files")

os.environ.setdefault("OTEL_INSTRUMENTATION_A2A_SDK_ENABLED", "false")
POSTGRES = os.environ.get("TEST_POSTGRES_URL")
REDIS = os.environ.get("TEST_REDIS_URL")
STOP_AT = ("done", "blocked", "approval_needed")


@dataclass
class Reply:
    """Everything that happened to one task, as the person saw it."""

    task_id: str
    conversation_id: str
    events: list[tuple[str, str, dict]] = field(default_factory=list)  # (id, type, data)
    status: str = ""

    def of(self, kind: str) -> list[dict]:
        return [data for _, k, data in self.events if k == kind]

    @property
    def text(self) -> str:
        return " ".join(d["text"] for d in self.of("message"))

    @property
    def approval(self) -> dict | None:
        found = self.of("approval_needed")
        return found[-1] if found else None

    @property
    def last_id(self) -> str:
        return self.events[-1][0] if self.events else "0"


@dataclass
class Person:
    """Someone with an account, using the public API like any other client."""

    http: httpx.AsyncClient
    email: str
    password: str
    id: str = ""

    async def log_in(self) -> None:
        reply = await self.http.post(
            "/v1/auth/login", json={"email": self.email, "password": self.password}
        )
        assert reply.status_code == 200, reply.text
        self.http.headers["Authorization"] = f"Bearer {reply.json()['access_token']}"

    async def start(self, message: str, conversation: str | None = None) -> httpx.Response:
        body = {"message": message, **({"conversation_id": conversation} if conversation else {})}
        return await self.http.post("/v1/tasks", json=body)

    async def ask(self, message: str, conversation: str | None = None) -> Reply:
        """Asks, and follows the events until there is an answer or a question back."""
        response = await self.start(message, conversation)
        assert response.status_code == 202, response.text
        started = response.json()
        reply = Reply(started["task_id"], started["conversation_id"], status=started["status"])
        await self.follow(reply)
        return reply

    async def follow(self, reply: Reply) -> Reply:
        headers = {"Last-Event-ID": reply.last_id}
        async with self.http.stream(
            "GET", f"/v1/tasks/{reply.task_id}/events", headers=headers
        ) as r:
            assert r.status_code == 200, await r.aread()
            event_id = kind = None
            async for line in r.aiter_lines():
                if line.startswith("id: "):
                    event_id = line[4:]
                elif line.startswith("event: "):
                    kind = line[7:]
                elif line.startswith("data: "):
                    reply.events.append((event_id, kind, json.loads(line[6:])))
                    if kind in STOP_AT:
                        break
        done = reply.of("done")
        reply.status = (
            done[-1]["status"] if done else ("waiting_approval" if reply.approval else reply.status)
        )
        return reply

    async def answer(
        self, reply: Reply, approve: bool, proposal: str | None = None
    ) -> httpx.Response:
        body = {"approve": approve}
        if approve:
            body["proposal"] = proposal or reply.approval["proposal"]
        return await self.http.post(f"/v1/tasks/{reply.task_id}/approval", json=body)

    async def approve(self, reply: Reply, approve: bool = True) -> Reply:
        response = await self.answer(reply, approve)
        assert response.status_code == 202, response.text
        return await self.follow(reply)

    async def orders(self) -> dict[str, int]:
        """This person's demo orders, item -> order number, read through the agents."""
        reply = await self.ask("Where is my order?")
        found = {}
        for line in reply.text.splitlines():
            if line.startswith("Order "):
                number, rest = line[6:].split(": ", 1)
                found[rest.split(",")[0]] = int(number)
        return found


@pytest_asyncio.fixture(scope="session")
async def stack(tmp_path_factory):
    if not POSTGRES or not REDIS:
        pytest.skip("needs TEST_POSTGRES_URL and TEST_REDIS_URL (see README: Tests)")
    stack = Stack(POSTGRES, REDIS, tmp_path_factory.mktemp("logs"))
    try:
        await stack.up()
        yield stack
    finally:
        await stack.down()


@pytest_asyncio.fixture
async def new_person(stack):
    """Creates people. Each comes from a different address, so that the limit per address
    does not slow the tests down."""
    clients = []

    async def create(tier: str = "free") -> Person:
        address = ".".join(str(secrets.randbelow(250) + 1) for _ in range(4))
        http = httpx.AsyncClient(
            base_url=stack.url("gateway"),
            headers={"X-Forwarded-For": address},
            timeout=60,
            trust_env=False,
        )
        clients.append(http)
        person = Person(http, f"{secrets.token_hex(6)}@example.com", secrets.token_hex(12))
        reply = await http.post(
            "/v1/auth/register", json={"email": person.email, "password": person.password}
        )
        assert reply.status_code == 202, reply.text
        await person.log_in()
        person.id = await stack.user_id(person.email, tier)
        return person

    yield create
    for http in clients:
        await http.aclose()


@pytest.fixture
def as_service(stack):
    """Signs tokens as any service, the way an attacker who stole that service's key could."""

    def make(name: str) -> Identity:
        return Identity(name, stack.private[name], stack.bundle)

    return make


@pytest.fixture
def stranger():
    """A service that is not in the trust bundle at all."""
    return Identity("orders-agent", Ed25519PrivateKey.generate(), {})
