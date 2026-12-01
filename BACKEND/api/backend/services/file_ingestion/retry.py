from __future__ import annotations

import asyncio
from dataclasses import dataclass
from typing import Callable, TypeVar
from zipfile import BadZipFile

import requests

from services.file_ingestion.models import ParserJob, RetryDisposition


T = TypeVar("T")


@dataclass(slots=True)
class RetryDecision:
    disposition: RetryDisposition
    reason: str
    delay_seconds: float = 0.0


class DefaultRetryPolicy:
    def classify_exception(self, exc: Exception) -> RetryDecision:
        if isinstance(exc, (requests.Timeout, requests.ConnectionError, TimeoutError)):
            return RetryDecision(RetryDisposition.RETRYABLE, "transient_fetch_error", 0.5)
        if isinstance(exc, BadZipFile):
            return RetryDecision(RetryDisposition.TERMINAL, "corrupt_excel_file")

        message = str(exc).lower()
        if "temporary" in message or "try again" in message or "timed out" in message:
            return RetryDecision(RetryDisposition.RETRYABLE, "transient_parser_error", 0.5)
        if "unsupported" in message or "unavailable tables" in message:
            return RetryDecision(RetryDisposition.REVIEW, "unsupported_layout")
        if "corrupt" in message or "file not found" in message:
            return RetryDecision(RetryDisposition.TERMINAL, "terminal_file_error")
        return RetryDecision(RetryDisposition.TERMINAL, "terminal_parser_error")

    async def run_with_retry(self, job: ParserJob, operation: Callable[[], T]) -> T:
        attempt = 0
        while True:
            attempt += 1
            try:
                return operation()
            except Exception as exc:
                decision = self.classify_exception(exc)
                if attempt >= job.max_attempts or decision.disposition != RetryDisposition.RETRYABLE:
                    raise
                await asyncio.sleep(decision.delay_seconds * attempt)

