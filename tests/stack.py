"""Runs all the services as real processes, against a real Redis and Postgres.

Eleven processes: the gateway, auth, guardrails, the LLM gateway, audit, two MCP tool
servers, two specialist agents, and the orchestrator's API and worker. Each gets its own
Ed25519 key, and all of them the same trust bundle, as in production.
"""

import asyncio
import base64
import json
import os
import secrets
import signal
import socket
import subprocess
import sys
import time
from pathlib import Path
from urllib.parse import quote, urlsplit, urlunsplit

import asyncpg
import httpx
import redis.asyncio as redis
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

ROOT = Path(__file__).resolve().parent.parent
ROLES = ("auth", "orchestrator", "orders_agent", "orders_tools", "audit")
# process name: (SERVICE module, identity name, extra environment)
PROCESSES = {
    "auth": ("auth", "auth", {}),
    "llm_gateway": ("llm_gateway", "llm-gateway", {}),
    "guardrails": ("guardrails", "guardrails", {}),
    "audit": ("audit", "audit", {}),
    "kb_tools": ("kb_tools", "kb-tools", {}),
    "orders_tools": ("orders_tools", "orders-tools", {}),
    "help_agent": ("specialist", "help-agent", {"AGENT": "help"}),
    "orders_agent": ("specialist", "orders-agent", {"AGENT": "orders"}),
    "orchestrator": ("orchestrator", "orchestrator", {}),
    "worker": ("orchestrator", "orchestrator", {"APP": "services.orchestrator.worker:app"}),
    "gateway": ("gateway", "gateway", {}),
}


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def b64(raw: bytes) -> str:
    return base64.b64encode(raw).decode()


class Stack:
    def __init__(self, postgres_url: str, redis_url: str, logs: Path):
        self.admin_url, self.redis_url, self.logs = postgres_url, redis_url, logs
        self.processes: dict[str, subprocess.Popen] = {}
        self.database = f"test_{secrets.token_hex(4)}"
        self.jwt_key = secrets.token_bytes(32)
        names = {name for _, name, _ in PROCESSES.values()}
        self.private = {n: Ed25519PrivateKey.generate() for n in names}
        self.bundle = {n: b64(k.public_key().public_bytes_raw()) for n, k in self.private.items()}
        self.memory_keys = {
            "lead": b64(secrets.token_bytes(32)),
            "orders": b64(secrets.token_bytes(32)),
        }
        # In Docker these logins already exist, with the passwords from .env: keep them.
        self.db_passwords = {
            role: os.environ.get(f"{role.upper()}_DB_PASSWORD") or f"{role}-{secrets.token_hex(16)}"
            for role in ROLES
        }
        self.ports = {p: free_port() for p in PROCESSES}

    def private_key(self, name: str) -> str:
        return b64(self.private[name].private_bytes_raw())

    # --- Database ---------------------------------------------------------------------

    def db_url(self, role: str | None = None) -> str:
        parts = urlsplit(self.admin_url)
        netloc = parts.netloc
        if role:
            netloc = f"{role}_svc:{quote(self.db_passwords[role])}@{parts.netloc.split('@')[1]}"
        return urlunsplit((parts.scheme, netloc, f"/{self.database}", "", ""))

    async def create_database(self) -> None:
        admin = await asyncpg.connect(self.admin_url)
        for role, password in self.db_passwords.items():
            exists = await admin.fetchval(
                "SELECT 1 FROM pg_roles WHERE rolname = $1", f"{role}_svc"
            )
            verb = "ALTER" if exists else "CREATE"
            await admin.execute(f"{verb} ROLE {role}_svc LOGIN PASSWORD '{password}'")
        await admin.execute(f"CREATE DATABASE {self.database}")
        await admin.close()
        owner = await asyncpg.connect(self.db_url())
        for script in ("02_schema.sql", "03_demo_data.sql"):
            await owner.execute((ROOT / "db" / script).read_text())
        await owner.close()

    async def user_id(self, email: str, tier: str = "free") -> str:
        owner = await asyncpg.connect(self.db_url())
        try:
            return str(
                await owner.fetchval(
                    "UPDATE auth.users SET tier = $2 WHERE email = $1 RETURNING id", email, tier
                )
            )
        finally:
            await owner.close()

    async def query(self, sql: str, *args):
        owner = await asyncpg.connect(self.db_url())
        try:
            return await owner.fetch(sql, *args)
        finally:
            await owner.close()

    async def drop_database(self) -> None:
        admin = await asyncpg.connect(self.admin_url)
        await admin.execute(f"DROP DATABASE IF EXISTS {self.database} WITH (FORCE)")
        await admin.close()

    # --- Processes --------------------------------------------------------------------

    def url(self, process: str) -> str:
        return f"http://127.0.0.1:{self.ports[process]}"

    def env_for(self, process: str) -> dict[str, str]:
        service, name, extra = PROCESSES[process]
        base = {
            "ENVIRONMENT": "development",
            "METRICS_PORT": "0",
            "HOST": "127.0.0.1",
            "SERVICE": service,
            "SERVICE_NAME": name,
            "SERVICE_PRIVATE_KEY": self.private_key(name),
            "TRUST_BUNDLE": json.dumps(self.bundle),
            "TRUST_BUNDLE_FILE": "/nonexistent",
            "REDIS_URL": self.redis_url,
            "OTEL_INSTRUMENTATION_A2A_SDK_ENABLED": "false",
            **extra,
        }
        agent = {
            "LLM_GATEWAY_URL": self.url("llm_gateway"),
            "GUARDRAILS_URL": self.url("guardrails"),
        }
        lead = {
            "DATABASE_URL": self.db_url("orchestrator"),
            "MEMORY_DATABASE_URL": self.db_url("orchestrator"),
            "MEMORY_KEY": self.memory_keys["lead"],
            "GUARDRAILS_URL": self.url("guardrails"),
        }
        own = {
            "auth": {"JWT_SIGNING_KEY": b64(self.jwt_key), "DATABASE_URL": self.db_url("auth")},
            "llm_gateway": {
                "MODELS_FILE": str(ROOT / "tests" / "models.test.yaml"),
                "LLM_ROUTES": "normal",
                "MOCK_LATENCY_MS": "20",
            },
            "guardrails": {"LLM_GATEWAY_URL": self.url("llm_gateway")},
            "audit": {"DATABASE_URL": self.db_url("audit")},
            "kb_tools": {},
            "orders_tools": {"DATABASE_URL": self.db_url("orders_tools"), "DEMO_ORDERS": "on"},
            "help_agent": agent
            | {
                "KB_TOOLS_URL": self.url("kb_tools") + "/mcp/",
                "PUBLIC_URL": self.url("help_agent") + "/",
            },
            "orders_agent": agent
            | {
                "ORDERS_TOOLS_URL": self.url("orders_tools") + "/mcp/",
                "PUBLIC_URL": self.url("orders_agent") + "/",
                "MEMORY_DATABASE_URL": self.db_url("orders_agent"),
                "MEMORY_KEY": self.memory_keys["orders"],
            },
            "orchestrator": lead,
            "worker": lead
            | agent
            | {
                "HELP_AGENT_URL": self.url("help_agent"),
                "ORDERS_AGENT_URL": self.url("orders_agent"),
                "WORKER_CONCURRENCY": "20",
                "ABANDONED_MS": "5000",
                "DRAIN_SECONDS": "5",
            },
            "gateway": {
                "AUTH_URL": self.url("auth"),
                "ORCHESTRATOR_URL": self.url("orchestrator"),
                "TRUSTED_PROXIES": "1",
            },
        }[process]
        return base | own

    def start(
        self, process: str, *, name: str | None = None, port: int | None = None, **extra
    ) -> None:
        """Start a process. A second copy needs its own name and port."""
        name = name or process
        env = {
            "PATH": os.environ["PATH"],
            "PYTHONPATH": str(ROOT),
            "PORT": str(port or self.ports[process]),
            **self.env_for(process),
            **extra,
        }
        log = open(self.logs / f"{name}.log", "ab")  # noqa: SIM115
        self.processes[name] = subprocess.Popen(
            [sys.executable, "-m", "common.run"], cwd=ROOT, env=env, stdout=log, stderr=log
        )

    async def wait_ready(self, *names_and_ports: tuple[str, int], seconds: float = 60) -> None:
        targets = names_and_ports or [(p, self.ports[p]) for p in PROCESSES]
        async with httpx.AsyncClient(trust_env=False) as http:
            for name, port in targets:
                deadline = time.monotonic() + seconds
                while True:
                    try:
                        if (await http.get(f"http://127.0.0.1:{port}/readyz")).status_code == 200:
                            break
                    except httpx.HTTPError:
                        pass
                    if time.monotonic() > deadline or self.processes[name].poll() is not None:
                        tail = (self.logs / f"{name}.log").read_text()[-4000:]
                        raise RuntimeError(f"{name} did not start:\n{tail}")
                    await asyncio.sleep(0.1)

    def stop(self, name: str, sig: int = signal.SIGTERM) -> None:
        process = self.processes.pop(name)
        process.send_signal(sig)
        try:
            process.wait(20)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait()

    async def restart(self, process: str, **extra) -> None:
        self.stop(process)
        self.start(process, **extra)
        await self.wait_ready((process, self.ports[process]))

    async def up(self) -> None:
        await self.create_database()
        client = redis.from_url(self.redis_url)
        await client.flushdb()
        await client.aclose()
        for process in PROCESSES:
            self.start(process)
        await self.wait_ready()

    async def down(self) -> None:
        for name in list(self.processes):
            self.stop(name)
        await self.drop_database()
