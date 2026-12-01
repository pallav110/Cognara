"""Logging filters for secrets that may appear in transport URLs."""

from __future__ import annotations

import logging
import re
from typing import Any


_TOKEN_QUERY_PARAM = re.compile(r"([?&]token=)[^&\s]+", re.IGNORECASE)


def redact_sensitive_query_params(value: Any) -> Any:
    if not isinstance(value, str):
        return value
    return _TOKEN_QUERY_PARAM.sub(r"\1[REDACTED]", value)


class SensitiveQueryParamFilter(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        record.msg = redact_sensitive_query_params(record.msg)
        if isinstance(record.args, tuple):
            record.args = tuple(redact_sensitive_query_params(value) for value in record.args)
        elif isinstance(record.args, dict):
            record.args = {
                key: redact_sensitive_query_params(value)
                for key, value in record.args.items()
            }
        return True


def install_sensitive_query_param_filter() -> None:
    """Redact WebSocket query tokens from Uvicorn access/error logs."""
    for logger_name in ("uvicorn.access", "uvicorn.error"):
        target = logging.getLogger(logger_name)
        if not any(isinstance(item, SensitiveQueryParamFilter) for item in target.filters):
            target.addFilter(SensitiveQueryParamFilter())


def install_document_intelligence_decision_logger() -> None:
    """Send decision-model INFO events directly to container stderr."""
    target = logging.getLogger("document_intelligence.decision")
    target.setLevel(logging.INFO)
    target.propagate = False
    if not any(
        getattr(handler, "_doc_intel_decision", False)
        for handler in target.handlers
    ):
        handler = logging.StreamHandler()
        handler.setFormatter(logging.Formatter("%(levelname)s: %(message)s"))
        handler._doc_intel_decision = True  # type: ignore[attr-defined]
        target.addHandler(handler)
