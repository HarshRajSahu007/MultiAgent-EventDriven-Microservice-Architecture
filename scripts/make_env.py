"""Writes .env with fresh random secrets and a key pair for every service.

python scripts/make_env.py            # stand-in model, no API key
python scripts/make_env.py anthropic  # Claude; then add your key to .env
python scripts/make_env.py gpt-6-luna # OpenAI; then add your key to .env

Each service gets its own Ed25519 private key (only that service sees it) and everyone
gets the trust bundle (all the public keys). In Kubernetes the private keys go into one
Secret per service, and the bundle into a ConfigMap: see deploy/k8s.
"""

import base64
import json
import secrets
import sys
from pathlib import Path

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

SERVICES = (
    "gateway",
    "auth",
    "orchestrator",
    "help-agent",
    "orders-agent",
    "kb-tools",
    "orders-tools",
    "guardrails",
    "llm-gateway",
    "audit",
)
PASSWORDS = (
    "POSTGRES",
    "AUTH_DB",
    "ORCHESTRATOR_DB",
    "ORDERS_AGENT_DB",
    "ORDERS_TOOLS_DB",
    "AUDIT_DB",
    "REDIS",
)

HEADER = """\
# Secrets for local use. Never commit this file. In production they belong in a secret
# manager, and each service gets only its own.
ENVIRONMENT=development

# Which models to use: mock, anthropic, anthropic-economy or gpt-6-luna
LLM_ROUTES={routes}
ANTHROPIC_API_KEY=
OPENAI_API_KEY=
# All model calls together stop at this amount per day; one task stops at TASK_LIMIT_USD.
DAILY_LIMIT_USD=20
TASK_LIMIT_USD=0.05
"""


def b64(raw: bytes) -> str:
    return base64.b64encode(raw).decode()


def main() -> None:
    routes = sys.argv[1] if len(sys.argv) > 1 else "mock"
    if routes not in ("mock", "anthropic", "anthropic-economy", "gpt-6-luna"):
        sys.exit(__doc__)
    path = Path(__file__).resolve().parent.parent / ".env"
    if path.exists():
        # The database was created with the old passwords, so never replace them silently.
        sys.exit(f"{path} already exists. Delete it first if you really want new secrets.")

    keys = {name: Ed25519PrivateKey.generate() for name in SERVICES}
    bundle = {name: b64(key.public_key().public_bytes_raw()) for name, key in keys.items()}
    lines = [HEADER.format(routes=routes)]
    lines.append("# Signs people's login tokens. Only the auth service gets it.")
    lines.append(f"JWT_SIGNING_KEY={b64(secrets.token_bytes(32))}\n")
    lines.append(
        "# One private key per service: it proves who is calling. Only that service gets it."
    )
    for name, key in keys.items():
        lines.append(f"{name.upper().replace('-', '_')}_PRIVATE_KEY={b64(key.private_bytes_raw())}")
    lines.append("\n# Everybody's public keys. Not secret.")
    lines.append(f"TRUST_BUNDLE={json.dumps(bundle, separators=(',', ':'))}\n")
    lines.append("# Each agent encrypts its own memory with its own key.")
    lines.append(f"LEAD_MEMORY_KEY={b64(secrets.token_bytes(32))}")
    lines.append(f"ORDERS_MEMORY_KEY={b64(secrets.token_bytes(32))}\n")
    lines += [f"{name}_PASSWORD={secrets.token_hex(32)}" for name in PASSWORDS]
    path.write_text("\n".join(lines) + "\n")
    path.chmod(0o600)
    print(f"Wrote {path}")
    print("Has this project run here before? Then delete its old database first, because it")
    print("still has the old passwords: docker compose down -v")


if __name__ == "__main__":
    main()
