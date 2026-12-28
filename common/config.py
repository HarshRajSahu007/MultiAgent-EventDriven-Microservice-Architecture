"""Settings come from environment variables, secrets from files or variables.

In production, secrets are mounted as files in /run/secrets. Environment variables
leak more easily: into crash reports, `docker inspect` and child processes.
"""

import os
from pathlib import Path


class ConfigError(RuntimeError):
    """Raised while starting, so a badly configured service never takes traffic."""


def env(name: str, default: str | None = None) -> str:
    value = os.environ.get(name, default)
    if value is None:
        raise ConfigError(f"{name} is not set. Run: python scripts/make_env.py")
    return value


def secret(name: str, *, min_length: int = 32) -> str:
    """Read a secret from its file, or else from the environment. Refuse weak ones."""
    file = Path(os.environ.get("SECRETS_DIR", "/run/secrets")) / name
    value = file.read_text().strip() if file.exists() else os.environ.get(name, "")
    if len(value) < min_length:
        raise ConfigError(f"{name} is missing or shorter than {min_length} characters")
    return value


def is_dev() -> bool:
    return env("ENVIRONMENT", "production") == "development"
