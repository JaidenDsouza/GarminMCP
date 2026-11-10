"""Logged-in Garmin client from saved tokens."""

from functools import lru_cache

from garminconnect import Garmin


class GarminNotConnected(RuntimeError):
    pass


@lru_cache(maxsize=1)
def get_garmin(tokenstore: str) -> Garmin:
    garmin = Garmin()
    try:
        garmin.login(tokenstore=tokenstore)
    except Exception as e:
        raise GarminNotConnected(
            "Could not log in to Garmin with saved tokens. "
            "Run `uv run garmin-mcp-login` in a terminal first."
        ) from e
    return garmin


def save_tokens(garmin: Garmin, tokenstore: str) -> None:
    """Persist tokens in case the library refreshed them."""
    garmin.client.dump(tokenstore)
