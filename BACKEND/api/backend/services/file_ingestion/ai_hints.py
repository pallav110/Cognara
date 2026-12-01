from __future__ import annotations

from services.file_ingestion.models import ParseResult


class FileParserAIHintService:
    """
    Privacy guard for file ingestion.

    We do not send spreadsheet content, headers, previews, or sample values to an
    external LLM. File parsing stays fully local and heuristic-driven.
    """

    def __init__(self, *, enabled: bool = False) -> None:
        self.enabled = False

    def should_enrich(self, parse_result: ParseResult) -> bool:
        return False

    async def enrich_parse_result(self, parse_result: ParseResult) -> ParseResult:
        return parse_result
