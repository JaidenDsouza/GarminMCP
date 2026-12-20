"""Expose expected errors to the model as ToolError.

The MCP SDK hides the message of any other exception from the client.
"""

import functools
from collections.abc import Callable
from typing import TypeVar

from mcp.server.mcpserver.exceptions import ToolError

from .garmin_client import GarminNotConnected, GarminUnavailable

F = TypeVar("F", bound=Callable)
EXPECTED = (ValueError, GarminNotConnected, GarminUnavailable)


def expected_errors(fn: F) -> F:
    @functools.wraps(fn)
    def wrapper(*args, **kwargs):
        try:
            return fn(*args, **kwargs)
        except EXPECTED as e:
            raise ToolError(str(e)) from e

    return wrapper
