from contextvars import ContextVar

call_run_id: ContextVar[str | None] = ContextVar("mcp_call_run_id", default=None)
call_stats: ContextVar[dict[str, int] | None] = ContextVar("mcp_call_stats", default=None)
