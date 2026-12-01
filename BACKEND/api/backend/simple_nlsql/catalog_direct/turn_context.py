"""Request/session context for catalog-direct non-data turns."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True)
class CatalogTurnContext:
    question: str
    user_name: str
    company_code: str
    connection_label: str
    engine: str  # "sql" | "mongodb"
    scope_names: list[str]
    kb_context_text: str
    user_tz: str
    user_localtime: str
    chat_history_snippet: str


def build_turn_context(
    *,
    question: str,
    connection: Any,
    scope_names: list[str],
    kb_context_text: str = "",
    user_name: str = "",
    company_code: str = "",
    user_tz: str | None = None,
    user_localtime: str | None = None,
    chat_history: list[dict[str, Any]] | None = None,
    engine: str,
) -> CatalogTurnContext:
    label = str(getattr(connection, "name", None) or getattr(connection, "database", "") or "connection")
    history_snippet = ""
    if chat_history:
        recent = chat_history[-4:]
        history_snippet = "\n".join(
            f"{item.get('role', 'user')}: {item.get('content', '')}" for item in recent
        )
    return CatalogTurnContext(
        question=str(question or "").strip(),
        user_name=str(user_name or "").strip(),
        company_code=str(company_code or "").strip(),
        connection_label=label,
        engine=engine,
        scope_names=[str(n) for n in scope_names if str(n).strip()],
        kb_context_text=str(kb_context_text or "").strip(),
        user_tz=str(user_tz or "UTC").strip() or "UTC",
        user_localtime=str(user_localtime or "").strip(),
        chat_history_snippet=history_snippet,
    )
