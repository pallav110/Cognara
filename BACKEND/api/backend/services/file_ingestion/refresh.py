from __future__ import annotations

from typing import Any, Dict

from services.file_ingestion import ParseMode, RefreshTrigger
from services.file_ingestion.orchestrator import SpreadsheetIngestionOrchestrator


class RefreshCoordinator:
    def __init__(self, orchestrator: SpreadsheetIngestionOrchestrator) -> None:
        self.orchestrator = orchestrator

    async def refresh_connection_schema(
        self,
        db,
        *,
        connection,
        user,
        force_refresh: bool = True,
    ) -> Dict[str, Any]:
        bundle = await self.orchestrator.parse_connection_source(
            db,
            connection=connection,
            user=user,
            mode=ParseMode.SCHEMA_ONLY,
            trigger=RefreshTrigger.MANUAL if force_refresh else RefreshTrigger.SOURCE_CHANGED,
            force_refresh=force_refresh,
            max_attempts=self.orchestrator.parse_max_attempts,
        )
        metadata_bundle = bundle["metadata_bundle"]
        parse_result = bundle["parse_result"]
        return {
            "connection_id": connection.id,
            "user_id": getattr(user, "id"),
            "schema_source": "file_parser",
            "schema_changed": bool(bundle.get("schema_changed", True)),
            "tables": metadata_bundle.get("tables", []),
            "metadata_status": metadata_bundle.get("metadata_status", "ready"),
            "cache_status": metadata_bundle.get("cache_status", "database"),
            "jev_snapshot": metadata_bundle.get("jev_snapshot"),
            "recommendations": [],
            "recommendation_status": "pending_refresh",
            "parse_confidence": parse_result.confidence,
            "requires_review": parse_result.requires_review,
            "warnings": [
                {
                    "code": warning.code,
                    "severity": warning.severity.value,
                    "message": warning.message,
                    "sheet_name": warning.sheet_name,
                    "table_name": warning.table_name,
                    "context": warning.context,
                }
                for warning in parse_result.warnings
            ],
        }
