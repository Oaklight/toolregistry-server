"""Tests for the shared, protocol-neutral argument validation module."""

from toolregistry_server.argument_validation import validation_details


class _ErrorDetail:
    def __init__(self, message: str, path: str = "q") -> None:
        self.path = path
        self.validator = "value_error"
        self.message = message


class _ValidationError(Exception):
    def __init__(self, *errors: _ErrorDetail) -> None:
        self.errors = list(errors)


def test_custom_validator_message_is_redacted() -> None:
    """Tool-author validator exceptions do not reach the client verbatim."""
    exc = _ValidationError(
        _ErrorDetail(
            "Validator 'custom validator' failed for value 'x' at 'q': "
            "/srv/secret leaked"
        )
    )
    [detail] = validation_details(exc)
    assert detail["msg"] == "Invalid value at 'q'"
    assert "/srv/secret" not in detail["msg"]


def test_model_validator_message_is_redacted() -> None:
    """A model validator's exception text is not returned to the client."""
    exc = _ValidationError(
        _ErrorDetail("Model validator failed for Form at '$': secret", path="$")
    )
    [detail] = validation_details(exc)
    assert detail["msg"] == "Invalid value at '$'"
    assert "secret" not in detail["msg"]


def test_schema_message_is_kept() -> None:
    """Schema-derived messages still tell the caller which field failed."""
    exc = _ValidationError(_ErrorDetail("Missing required field 'query' at '$'"))
    [detail] = validation_details(exc)
    assert detail["msg"] == "Missing required field 'query' at '$'"
