"""Non-Data Feedback feature package.

Self-contained home for the "company knowledge / terminology" feedback flow
(as opposed to SQL-correction feedback). Everything specific to this feature
lives here:

  - service.py    — LLM relevance scoring + prose-rule distillation
  - ingestion.py  — submit-time handler (called from the feedback router)
  - retrieval.py  — fetch + format admin-approved rules for prompt injection
  - tracing.py    — optional LangSmith tracing shim

Framework touchpoints that must remain in their canonical locations (and simply
delegate here): the ``relevance_score`` column on the Feedback model
(models.py), its admin API schema field (schemas.py), the feedback submit
endpoint (routers/feedback.py), the admin review endpoint (routers/
admin_knowledge.py), and the DB migration (migrations/sql/).
"""
from __future__ import annotations

from nlsql.non_data_feedback.ingestion import handle_non_data_feedback
from nlsql.non_data_feedback.retrieval import (
    fetch_approved_company_knowledge,
    format_approved_knowledge_block,
    parse_connection_id,
)
from nlsql.non_data_feedback.service import (
    NON_DATA_RELEVANCE_THRESHOLD,
    evaluate_non_data_feedback,
    process_non_data_feedback,
)

__all__ = [
    "handle_non_data_feedback",
    "fetch_approved_company_knowledge",
    "format_approved_knowledge_block",
    "parse_connection_id",
    "NON_DATA_RELEVANCE_THRESHOLD",
    "evaluate_non_data_feedback",
    "process_non_data_feedback",
]
