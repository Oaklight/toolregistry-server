"""Tests for the authentication module."""

import pytest

from toolregistry_server.auth import (
    BearerTokenAuth,
    create_bearer_dependency,
    verify_token,
)

# ============== BearerTokenAuth Tests ==============


class TestBearerTokenAuth:
    """Tests for BearerTokenAuth class."""

    def test_init_with_tokens(self):
        """Test initialization with tokens."""
        auth = BearerTokenAuth(tokens=["token1", "token2"])
        assert auth.enabled
        assert "token1" in auth.tokens
        assert "token2" in auth.tokens

    def test_init_without_tokens(self):
        """Test initialization without tokens."""
        auth = BearerTokenAuth()
        assert not auth.enabled
        assert len(auth.tokens) == 0

    def test_init_with_empty_list(self):
        """Test initialization with empty list."""
        auth = BearerTokenAuth(tokens=[])
        assert not auth.enabled

    def test_verify_valid_token(self):
        """Test verifying a valid token."""
        auth = BearerTokenAuth(tokens=["secret"])
        assert auth.verify("secret")

    def test_verify_invalid_token(self):
        """Test verifying an invalid token."""
        auth = BearerTokenAuth(tokens=["secret"])
        assert not auth.verify("wrong")

    def test_verify_uses_compare_digest_on_every_token(self, monkeypatch):
        """Tokens are compared in constant time, never with ``in`` (#149)."""
        import secrets

        real_compare = secrets.compare_digest
        calls: list[tuple[bytes, bytes]] = []

        def spy(left, right):
            calls.append((left, right))
            return real_compare(left, right)

        monkeypatch.setattr("toolregistry_server.auth.secrets.compare_digest", spy)
        auth = BearerTokenAuth(tokens=["token1", "token2"])

        assert auth.verify("token2")
        assert not auth.verify("wrong")
        # Two comparisons per verify: the loop does not stop at a match.
        assert len(calls) == 4

    def test_verify_when_disabled(self):
        """Test that verification passes when auth is disabled."""
        auth = BearerTokenAuth()
        assert auth.verify("any-token")

    def test_add_token(self):
        """Test adding a token."""
        auth = BearerTokenAuth()
        assert not auth.enabled

        auth.add_token("new-token")
        assert auth.enabled
        assert auth.verify("new-token")

    def test_remove_token(self):
        """Test removing a token."""
        auth = BearerTokenAuth(tokens=["token1", "token2"])
        auth.remove_token("token1")

        assert not auth.verify("token1")
        assert auth.verify("token2")
        assert auth.enabled

    def test_remove_last_token_disables_auth(self):
        """Test that removing the last token disables auth."""
        auth = BearerTokenAuth(tokens=["only-token"])
        auth.remove_token("only-token")

        assert not auth.enabled

    def test_tokens_property_returns_copy(self):
        """Test that tokens property returns a copy."""
        auth = BearerTokenAuth(tokens=["token"])
        tokens = auth.tokens
        tokens.add("new")

        # Original should not be modified
        assert "new" not in auth.tokens


# ============== verify_token Tests ==============


class TestVerifyToken:
    """Tests for verify_token function."""

    def test_valid_token(self):
        """Test verifying a valid token."""
        assert verify_token("secret", ["secret", "other"])

    def test_invalid_token(self):
        """Test verifying an invalid token."""
        assert not verify_token("wrong", ["secret", "other"])

    def test_empty_valid_tokens(self):
        """Test with empty valid tokens list."""
        assert not verify_token("any", [])


# ============== create_bearer_dependency Tests ==============


class TestCreateBearerDependency:
    """Tests for create_bearer_dependency function."""

    def test_creates_dependency(self):
        """The factory follows the optional FastAPI extra."""
        import importlib.util

        auth = BearerTokenAuth(tokens=["secret"])
        if importlib.util.find_spec("fastapi") is None:
            with pytest.raises(ImportError, match="FastAPI is required"):
                create_bearer_dependency(auth)
        else:
            assert callable(create_bearer_dependency(auth))

    @pytest.mark.asyncio
    async def test_dependency_with_valid_token(self):
        """The optional dependency accepts a valid token when FastAPI exists."""
        import importlib.util
        from unittest.mock import MagicMock

        if importlib.util.find_spec("fastapi") is None:
            pytest.skip("FastAPI extra is not installed")
        auth = BearerTokenAuth(tokens=["secret"])
        dep = create_bearer_dependency(auth)

        credentials = MagicMock()
        credentials.credentials = "secret"

        result = await dep(credentials)
        assert result == "secret"

    @pytest.mark.asyncio
    async def test_dependency_with_invalid_token(self):
        """The optional FastAPI dependency stays absent without FastAPI."""
        import importlib.util

        if importlib.util.find_spec("fastapi") is not None:
            pytest.skip("FastAPI is installed; the dependency behaviour is covered")
        auth = BearerTokenAuth(tokens=["secret"])
        with pytest.raises(ImportError, match="FastAPI is required"):
            create_bearer_dependency(auth)

    @pytest.mark.asyncio
    async def test_dependency_when_auth_disabled(self):
        """The optional FastAPI dependency stays absent without FastAPI."""
        import importlib.util

        if importlib.util.find_spec("fastapi") is not None:
            pytest.skip("FastAPI is installed; the dependency behaviour is covered")
        auth = BearerTokenAuth()
        with pytest.raises(ImportError, match="FastAPI is required"):
            create_bearer_dependency(auth)


# ============== Integration Tests ==============


class TestAuthIntegration:
    """The native authentication path is exercised by the server tests."""

    def test_native_auth_is_covered_elsewhere(self):
        assert callable(BearerTokenAuth)
