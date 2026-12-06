"""Password hashing helpers using Argon2id via pwdlib."""

from functools import lru_cache
import secrets

from pwdlib import PasswordHash


class PasswordService:
    """Hash passwords and verify submitted passwords without storing plaintext."""

    def __init__(self) -> None:
        self._hasher = PasswordHash.recommended()

    def hash(self, password: str) -> str:
        return self._hasher.hash(password)

    def verify(self, password: str, password_hash: str) -> bool:
        try:
            return self._hasher.verify(password, password_hash)
        except (ValueError, TypeError):
            return False

    @classmethod
    @lru_cache(maxsize=1)
    def _dummy_hash(cls) -> str:
        """Cache a throwaway hash so unknown-email login attempts do comparable work."""
        return PasswordHash.recommended().hash(secrets.token_urlsafe(32))

    def verify_for_login(self, password: str, password_hash: str | None) -> bool:
        matched = self.verify(password, password_hash or self._dummy_hash())
        return password_hash is not None and matched
