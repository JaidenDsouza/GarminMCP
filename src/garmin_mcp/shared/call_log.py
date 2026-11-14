"""Log the raw arguments of every tool call, before validation, to the server log (stderr)."""

import json
import logging
from typing import Any

logger = logging.getLogger("garmin_mcp.calls")


def _raw(params: Any) -> dict:
    if params is None:
        return {}
    if hasattr(params, "model_dump"):
        return params.model_dump(by_alias=True, exclude_none=True)
    return dict(params)


async def log_tool_calls(ctx: Any, call_next: Any) -> Any:
    if ctx.method == "tools/call":
        params = _raw(ctx.params)
        logger.info(
            "tools/call %s arguments=%s",
            params.get("name"),
            json.dumps(params.get("arguments"), default=str)[:500],
        )
    return await call_next(ctx)
