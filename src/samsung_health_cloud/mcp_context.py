from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar

call_run_id: ContextVar[str | None] = ContextVar("mcp_call_run_id", default=None)
call_stats: ContextVar[dict[str, int] | None] = ContextVar("mcp_call_stats", default=None)


@contextmanager
def bound_call(run_id: str) -> Iterator[dict[str, int]]:
    """Bind the run ID and fresh stats to the current tool call."""
    stats: dict[str, int] = {}
    token = call_run_id.set(run_id)
    stats_token = call_stats.set(stats)
    try:
        yield stats
    finally:
        call_stats.reset(stats_token)
        call_run_id.reset(token)
