"""What one run of an agent knows about the task it is working on.

This lives in LangGraph's *runtime context*, and also in a ContextVar while a node runs.
Neither is ever written to a checkpoint. That matters: the task token and the approval
grant are short-lived credentials, and must not sit in a database for weeks.

The ContextVar is how the tokens reach the model client and the tool clients. They are not
passed as arguments on purpose: LangChain hands arguments to its callbacks and tracers,
and a credential has no business in a trace.
"""

from collections.abc import Awaitable, Callable
from contextvars import ContextVar
from dataclasses import dataclass, field

from common.identity import TaskContext


@dataclass
class RunContext:
    task: TaskContext
    # Set only on the run that follows a person's "yes". Passed to the tool as a header,
    # never shown to the model.
    grant: str | None = None
    # Progress for the person ("Asking the orders team..."). Only the lead agent has one.
    emit: Callable[[str, dict], Awaitable[None]] | None = None
    # Returns True once the person pressed "stop".
    cancelled: Callable[[], Awaitable[bool]] | None = None
    # Filled in as the run goes, for the task's audit record and its cost.
    spent_usd: float = field(default=0.0)

    async def progress(self, kind: str, **data) -> None:
        if self.emit:
            await self.emit(kind, data)

    async def stop_requested(self) -> bool:
        return bool(self.cancelled and await self.cancelled())


CURRENT: ContextVar[RunContext] = ContextVar("current_run")


def current() -> RunContext:
    try:
        return CURRENT.get()
    except LookupError as exc:  # a bug, not a user error: fail loudly
        raise RuntimeError("No task in this context: tools and models run inside a node") from exc
