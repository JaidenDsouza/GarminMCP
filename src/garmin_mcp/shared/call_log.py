"""Log every tool call to the server log (stderr).

Locally the raw arguments are logged too, before validation, which helps debug what
a client actually sends. On a hosted server only the tool name is logged: arguments
can hold other people's notes about injuries and goals.
"""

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


def tool_call_logger(include_arguments: bool):
    async def log_tool_calls(ctx: Any, call_next: Any) -> Any:
        if ctx.method == "tools/call":
            params = _raw(ctx.params)
            if include_arguments:
                logger.info("tools/call %s arguments=%s", params.get("name"),
                            json.dumps(params.get("arguments"), default=str)[:500])
            else:
                logger.info("tools/call %s", params.get("name"))
        return await call_next(ctx)

    return log_tool_calls
