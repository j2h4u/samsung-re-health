from contextvars import ContextVar

_call_run_id: ContextVar[str | None] = ContextVar("mcp_call_run_id", default=None)
_call_stats: ContextVar[dict[str, int] | None] = ContextVar("mcp_call_stats", default=None)
