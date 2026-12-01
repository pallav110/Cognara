import logging

from core.logging_filters import (
    SensitiveQueryParamFilter,
    install_document_intelligence_decision_logger,
    redact_sensitive_query_params,
)


def test_redacts_token_without_removing_other_websocket_query_params():
    value = "/ws/notifications?token=secret.jwt.value&tz=Asia%2FCalcutta&offset=-330"
    assert redact_sensitive_query_params(value) == (
        "/ws/notifications?token=[REDACTED]&tz=Asia%2FCalcutta&offset=-330"
    )


def test_logging_filter_redacts_tuple_arguments_before_formatting():
    record = logging.LogRecord(
        "uvicorn.error",
        logging.INFO,
        __file__,
        1,
        "WebSocket %s [accepted]",
        ("/ws/notifications?token=secret&tz=UTC",),
        None,
    )
    assert SensitiveQueryParamFilter().filter(record) is True
    assert "secret" not in record.getMessage()
    assert "token=[REDACTED]&tz=UTC" in record.getMessage()


def test_decision_logger_uses_single_info_stream_handler():
    decision_logger = logging.getLogger("document_intelligence.decision")
    previous_decision_handlers = list(decision_logger.handlers)
    previous_level = decision_logger.level
    previous_propagate = decision_logger.propagate
    try:
        decision_logger.handlers = []
        install_document_intelligence_decision_logger()
        assert decision_logger.level == logging.INFO
        assert decision_logger.propagate is False
        assert len(decision_logger.handlers) == 1
        assert isinstance(decision_logger.handlers[0], logging.StreamHandler)
        assert getattr(decision_logger.handlers[0], "_doc_intel_decision") is True

        install_document_intelligence_decision_logger()
        assert len(decision_logger.handlers) == 1
    finally:
        decision_logger.handlers = previous_decision_handlers
        decision_logger.setLevel(previous_level)
        decision_logger.propagate = previous_propagate
