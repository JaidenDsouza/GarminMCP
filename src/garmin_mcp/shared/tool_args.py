"""Argument types shared by tools.

All arguments are strings because Claude Desktop drops integer tool arguments;
JSON Schema patterns keep the type guidance.
"""

from datetime import date
from typing import Annotated

from pydantic import Field

DateArg = Annotated[str, Field(pattern=r"^\d{4}-\d{2}-\d{2}$", description="Date, YYYY-MM-DD.")]


def parse_date(value: str) -> date:
    try:
        return date.fromisoformat(value)
    except ValueError:
        raise ValueError(f"Invalid date {value!r}; use YYYY-MM-DD.") from None
