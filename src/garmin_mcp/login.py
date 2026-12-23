"""Interactive Garmin login. Tokens are saved encrypted in the database; the password is not stored."""

import sys
from getpass import getpass
from pathlib import Path

from garminconnect import Garmin

from .shared.config import load_settings
from .shared.crypto import new_key
from .shared.db import make_engine, session_factory as open_db
from .shared.garmin_client import GarminAccess
from .shared.users import current_user_id

OLD_TOKEN_DIR = Path("~/.garminconnect").expanduser()


def main() -> None:
    settings = load_settings()
    if not settings.token_key:
        print(
            "GARMIN_MCP_TOKEN_KEY is not set. It encrypts the Garmin tokens in the database.\n"
            f"Here is a new key:\n\n  {new_key()}\n\n"
            "Keep it somewhere safe, set it in this shell and in the server's environment\n"
            "(Claude Desktop: the \"env\" of the garmin server), then run this again."
        )
        sys.exit(1)

    email = input("Garmin email: ").strip()
    password = getpass("Garmin password (hidden): ")
    garmin = Garmin(email=email, password=password, prompt_mfa=lambda: input("MFA code: ").strip())
    garmin.login()

    settings.data_dir.mkdir(parents=True, exist_ok=True)
    session_factory = open_db(make_engine(settings.database_url))
    GarminAccess(session_factory, settings.token_key).save_login(current_user_id(session_factory), garmin)
    print(f"Logged in as {garmin.get_full_name()}. Tokens saved, encrypted, in the database.")
    if OLD_TOKEN_DIR.exists():
        print(f"The old token folder {OLD_TOKEN_DIR} is no longer used. Delete it: rm -r {OLD_TOKEN_DIR}")
