"""
Authentication module for ToolRegistry Server.

This module provides authentication utilities for securing
ToolRegistry server endpoints.

Main Components:
    - BearerTokenAuth: constant-time bearer token verification
    - verify_token: functional token verification utility

Example:
    ```python
    from toolregistry_server.auth import BearerTokenAuth

    auth = BearerTokenAuth(tokens=["secret-token"])
    assert auth.verify("secret-token")
    ```
"""

import hashlib
import secrets
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Iterable, Sequence


def _token_digest(token: str) -> bytes:
    """Return the SHA-256 digest of *token*.

    Comparing fixed-size digests keeps ``secrets.compare_digest`` from
    leaking the length of a configured token.
    """
    return hashlib.sha256(token.encode("utf-8")).digest()


def _tokens_match(candidate: str, valid_tokens: "Iterable[str]") -> bool:
    """Compare *candidate* against every valid token in constant time.

    Every configured token is compared: returning on the first match would
    leak its position through timing.
    """
    candidate_digest = _token_digest(candidate)
    matched = False
    for valid in valid_tokens:
        if secrets.compare_digest(candidate_digest, _token_digest(valid)):
            matched = True
    return matched


class BearerTokenAuth:
    """Bearer token authentication handler.

    This class provides constant-time bearer token verification.
    It supports multiple valid tokens and constant-time comparison of all of them.

    Attributes:
        tokens: Set of valid tokens.

    Example:
        ```python
        auth = BearerTokenAuth(tokens=["token1", "token2"])
        auth.verify("token1")   # True
        auth.verify("invalid")  # False
        ```
    """

    def __init__(self, tokens: "Sequence[str] | None" = None) -> None:
        """Initialize the authentication handler.

        Args:
            tokens: List of valid tokens. If None or empty, authentication
                   is disabled (all requests pass).
        """
        self._tokens: set[str] = set(tokens) if tokens else set()
        self._enabled = bool(self._tokens)

    @property
    def enabled(self) -> bool:
        """Check if authentication is enabled.

        Returns:
            True if at least one token is configured.
        """
        return self._enabled

    @property
    def tokens(self) -> set[str]:
        """Get the set of valid tokens.

        Returns:
            Set of valid tokens.
        """
        return self._tokens.copy()

    def verify(self, token: str) -> bool:
        """Verify a token in constant time.

        Args:
            token: The token to verify.

        Returns:
            True if the token is valid or auth is disabled.
        """
        if not self._enabled:
            return True
        return _tokens_match(token, self._tokens)

    def add_token(self, token: str) -> None:
        """Add a valid token.

        Args:
            token: The token to add.
        """
        self._tokens.add(token)
        self._enabled = True

    def remove_token(self, token: str) -> None:
        """Remove a token.

        Args:
            token: The token to remove.
        """
        self._tokens.discard(token)
        self._enabled = bool(self._tokens)


def verify_token(token: str, valid_tokens: "Sequence[str]") -> bool:
    """Verify a token against a list of valid tokens in constant time.

    Args:
        token: The token to verify.
        valid_tokens: List of valid tokens.

    Returns:
        True if the token is in the valid tokens list.
    """
    return _tokens_match(token, valid_tokens)


def load_tokens(
    tokens_path: str | None = None,
    *,
    env_var: str | None = "API_BEARER_TOKEN",
) -> list[str]:
    """Load bearer tokens from a file and/or environment variable.

    Reads tokens from both sources and deduplicates:

    1. ``tokens_path`` file (one token per line, ``#`` comments skipped)
    2. ``env_var`` environment variable (comma-separated)

    Args:
        tokens_path: Path to a tokens file, or ``None``.
        env_var: Environment variable name to read comma-separated tokens
            from.  Pass ``None`` to skip env var reading.

    Returns:
        Deduplicated list of tokens.  Empty list if none configured.

    Raises:
        FileNotFoundError: If *tokens_path* is given but does not exist.
    """
    import os
    from pathlib import Path

    seen: dict[str, None] = {}  # ordered dedup

    # File source
    if tokens_path is not None:
        path = Path(tokens_path)
        if not path.exists():
            raise FileNotFoundError(f"Tokens file not found: {tokens_path}")
        for line in path.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if line and not line.startswith("#"):
                seen[line] = None

    # Env var source
    if env_var:
        env_val = os.environ.get(env_var, "").strip()
        if env_val:
            for t in env_val.split(","):
                t = t.strip()
                if t:
                    seen[t] = None

    return list(seen)


__all__ = [
    "BearerTokenAuth",
    "load_tokens",
    "verify_token",
]
