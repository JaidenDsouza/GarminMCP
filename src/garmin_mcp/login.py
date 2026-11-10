"""Interactive Garmin login. Only session tokens are saved; the password is not stored."""

from getpass import getpass

from garminconnect import Garmin

from .shared.config import load_settings


def main() -> None:
    tokenstore = load_settings().garmin_tokenstore
    email = input("Garmin email: ").strip()
    password = getpass("Garmin password (hidden): ")
    garmin = Garmin(
        email=email,
        password=password,
        prompt_mfa=lambda: input("MFA code: ").strip(),
    )
    garmin.login(tokenstore=tokenstore)
    garmin.client.dump(tokenstore)
    print(f"Logged in as {garmin.get_full_name()}. Tokens saved to {tokenstore}")
