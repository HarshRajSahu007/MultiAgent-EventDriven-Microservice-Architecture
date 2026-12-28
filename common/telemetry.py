"""Logs and metrics.

Rule for the whole project: log what happened, never what was said. Prompts,
answers, emails and tokens must not reach the logs, because logs are copied to
more places, and read by more people, than the database is.
"""

import json
import logging
import sys
import time
from contextlib import contextmanager
from contextvars import ContextVar

from prometheus_client import Counter, Gauge, Histogram

# Set once per request by the middleware in web.py. Every log line carries it,
# so one ID finds the same message in all six services.
request_id: ContextVar[str] = ContextVar("request_id", default="-")

REQUESTS = Counter("http_requests_total", "Finished requests", ["service", "route", "status"])
LATENCY = Histogram(
    "http_request_seconds",
    "Time until the last byte was sent",
    ["service", "route"],
    buckets=(0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1, 2.5, 5, 10, 30, 60, 120),
)
STREAMS = Gauge("streams_in_flight", "Answers being written right now", ["service"])


class OpenStreams:
    """Counts the answers this process is working on, so that it can refuse new ones in time.

    Processor load does not show this danger. When the AI provider gets slow, answers
    pile up while the processor has less to do than before.
    """

    def __init__(self):
        self.count = 0

    @contextmanager
    def track(self, service: str):
        self._change(service, +1)
        try:
            yield
        finally:
            self._change(service, -1)

    def _change(self, service: str, by: int) -> None:
        self.count += by
        STREAMS.labels(service).set(self.count)


open_streams = OpenStreams()


class JsonFormatter(logging.Formatter):
    def __init__(self, service: str):
        super().__init__()
        self.service = service

    def format(self, record: logging.LogRecord) -> str:
        entry = {
            "time": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(record.created)),
            "level": record.levelname.lower(),
            "service": self.service,
            "request_id": request_id.get(),
            "event": record.getMessage(),
            **getattr(record, "fields", {}),
        }
        if record.exc_info:
            entry["exception"] = self.formatException(record.exc_info)
        # json.dumps escapes newlines, so nobody can forge an extra log line.
        return json.dumps(entry, default=str)


def setup_logging(service: str) -> None:
    handler = logging.StreamHandler(sys.stdout)
    handler.setFormatter(JsonFormatter(service))
    logging.basicConfig(level=logging.INFO, handlers=[handler], force=True)
    for noisy in ("httpx", "httpx2", "httpcore", "httpcore2", "uvicorn.access"):
        logging.getLogger(noisy).setLevel(logging.WARNING)


def log(event: str, *, level: int = logging.INFO, exc_info: bool = False, **fields) -> None:
    logging.getLogger("app").log(level, event, extra={"fields": fields}, exc_info=exc_info)
