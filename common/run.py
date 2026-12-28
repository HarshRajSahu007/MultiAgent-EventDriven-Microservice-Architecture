"""Starts one service: SERVICE=gateway python -m common.run

APP picks a different entry point in the same package, for example the orchestrator's
workers: APP=services.orchestrator.worker:app
"""

import uvicorn

from common.config import env

if __name__ == "__main__":
    uvicorn.run(
        env("APP", f"services.{env('SERVICE')}.app:app"),
        host=env("HOST", "0.0.0.0"),  # noqa: S104 - inside a container, that is its own network
        port=int(env("PORT", "8080")),
        access_log=False,  # web.py writes a structured line instead
        server_header=False,
        proxy_headers=False,  # the gateway reads X-Forwarded-For itself, with care
        # On a deploy, give open event streams and running tasks time to finish.
        timeout_graceful_shutdown=60,
    )
