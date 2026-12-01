"""Tests for Jev client error mapping and runtime settings integration."""

from __future__ import annotations

from unittest.mock import MagicMock, patch

from langchain_typesafe.client import (
    TypeSafeAPIConnectionError,
    TypeSafeAuthenticationError,
    TypeSafeInternalServerError,
    TypeSafeRateLimitError,
)

from jev_nlsql.jev_client import (
    JevNotConfiguredError,
    clear_jev_classifier_cache,
    get_jev_classifier,
    is_jev_service_error,
    user_message_for_jev_error,
)


def _typesafe_error(exc_type, message: str):
    return exc_type(
        503,
        {"error": message},
        {},
        message=message,
        endpoint="https://api.typesafe.ai/v1/systemone",
    )


def test_is_jev_service_error_matches_typesafe_errors():
    assert is_jev_service_error(
        _typesafe_error(
            TypeSafeInternalServerError,
            "POST https://api.typesafe.ai/v1/systemone: 503 Service Unavailable",
        )
    )
    assert is_jev_service_error(JevNotConfiguredError("missing key"))
    assert not is_jev_service_error(ValueError("unexpected bug"))


def test_user_message_for_internal_server_error():
    message = user_message_for_jev_error(
        _typesafe_error(
            TypeSafeInternalServerError,
            "POST https://api.typesafe.ai/v1/systemone: 503 Service Unavailable",
        )
    )
    assert "temporarily unavailable" in message.lower()
    assert "schema-ranking" in message.lower()


def test_user_message_for_rate_limit():
    message = user_message_for_jev_error(
        _typesafe_error(TypeSafeRateLimitError, "rate limited")
    )
    assert "busy" in message.lower()


def test_user_message_for_missing_api_key():
    message = user_message_for_jev_error(JevNotConfiguredError("missing key"))
    assert "not configured" in message.lower()
    assert "administrator" in message.lower()


def test_user_message_for_connection_error():
    message = user_message_for_jev_error(TypeSafeAPIConnectionError("connection failed"))
    assert "reach" in message.lower()


def test_user_message_for_auth_error():
    message = user_message_for_jev_error(
        _typesafe_error(TypeSafeAuthenticationError, "invalid key")
    )
    assert "not authorized" in message.lower()


def test_get_jev_classifier_raises_when_runtime_key_missing():
    with patch("jev_nlsql.jev_client.get_jev_api_key", return_value=None):
        try:
            get_jev_classifier()
        except JevNotConfiguredError as exc:
            assert "superadmin runtime settings" in str(exc)
        else:
            raise AssertionError("expected JevNotConfiguredError")


def test_get_jev_classifier_uses_runtime_settings_key():
    clear_jev_classifier_cache()
    mock_classifier = MagicMock(name="TypeSafeClassifier")
    with patch("jev_nlsql.jev_client.get_jev_api_key", return_value="ts_live_test_key"), patch(
        "jev_nlsql.jev_client.TypeSafeClassifier",
        return_value=mock_classifier,
    ) as classifier_ctor:
        first = get_jev_classifier()
        second = get_jev_classifier()

    assert first is mock_classifier
    assert second is mock_classifier
    classifier_ctor.assert_called_once_with(
        api_key="ts_live_test_key",
        model="jev-latest",
        timeout=60.0,
    )
