"""Encryption for secrets stored in the database (Fernet: AES-128-CBC + HMAC).

The key comes from the environment and is never stored next to the data, so a
leaked database or backup alone doesn't reveal the secrets.
"""

from cryptography.fernet import Fernet, InvalidToken

__all__ = ["InvalidToken", "decrypt", "encrypt", "new_key"]


def new_key() -> str:
    return Fernet.generate_key().decode()


def encrypt(key: str, plaintext: str) -> str:
    return Fernet(key.encode()).encrypt(plaintext.encode()).decode()


def decrypt(key: str, ciphertext: str) -> str:
    return Fernet(key.encode()).decrypt(ciphertext.encode()).decode()
