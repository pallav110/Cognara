"""
Unit tests for claim_service.py (Task 2).
Validates SEMANTIC_CLAIM_TYPES export and list_run_claims filtering by source_kind and claim_types.
"""

import pytest
from unittest.mock import AsyncMock, MagicMock
from sqlalchemy.sql import Select

from knowledge_base.governance.claim_service import (
    SEMANTIC_CLAIM_TYPES,
    list_run_claims,
)
from models import KBKnowledgeClaim


def test_semantic_claim_types_constant():
    """Verify SEMANTIC_CLAIM_TYPES contains the required 6 claim types."""
    expected = {
        "metric_definition",
        "kpi_target",
        "business_rule",
        "glossary_definition",
        "role_semantics",
        "flow_state",
    }
    assert SEMANTIC_CLAIM_TYPES == expected


@pytest.mark.asyncio
async def test_list_run_claims_filtering():
    """Verify list_run_claims builds correct SQL query with source_kind and claim_types filters."""
    db = AsyncMock()
    mock_res = MagicMock()
    mock_res.scalars.return_value.all.return_value = []
    db.execute.return_value = mock_res

    # 1. Scope only
    await list_run_claims(
        db, company_code="COMP", connection_id=1, run_id="run_1"
    )
    assert db.execute.called
    stmt = db.execute.call_args[0][0]
    assert isinstance(stmt, Select)
    # Check compiled SQL query representation
    sql_str = str(stmt.compile(compile_kwargs={"literal_binds": True}))
    assert "kb_knowledge_claims.company_code = 'COMP'" in sql_str
    assert "kb_knowledge_claims.connection_id = 1" in sql_str
    assert "kb_knowledge_claims.run_id = 'run_1'" in sql_str
    assert "kb_knowledge_claims.source_kind =" not in sql_str
    assert "kb_knowledge_claims.claim_type IN" not in sql_str

    # 2. Scope + source_kind
    db.reset_mock()
    db.execute.return_value = mock_res
    await list_run_claims(
        db, company_code="COMP", connection_id=1, run_id="run_1", source_kind="document"
    )
    stmt = db.execute.call_args[0][0]
    sql_str = str(stmt.compile(compile_kwargs={"literal_binds": True}))
    assert "kb_knowledge_claims.source_kind = 'document'" in sql_str
    assert "kb_knowledge_claims.claim_type IN" not in sql_str

    # 3. Scope + claim_types
    db.reset_mock()
    db.execute.return_value = mock_res
    await list_run_claims(
        db,
        company_code="COMP",
        connection_id=1,
        run_id="run_1",
        claim_types=["metric_definition", "kpi_target"],
    )
    stmt = db.execute.call_args[0][0]
    sql_str = str(stmt.compile(compile_kwargs={"literal_binds": True}))
    assert "kb_knowledge_claims.claim_type IN ('metric_definition', 'kpi_target')" in sql_str
    assert "kb_knowledge_claims.source_kind =" not in sql_str

    # 4. Scope + source_kind + claim_types (both applied)
    db.reset_mock()
    db.execute.return_value = mock_res
    await list_run_claims(
        db,
        company_code="COMP",
        connection_id=1,
        run_id="run_1",
        source_kind="document",
        claim_types=SEMANTIC_CLAIM_TYPES,
    )
    stmt = db.execute.call_args[0][0]
    sql_str = str(stmt.compile(compile_kwargs={"literal_binds": True}))
    assert "kb_knowledge_claims.source_kind = 'document'" in sql_str
    assert "kb_knowledge_claims.claim_type IN (" in sql_str
    for ct in SEMANTIC_CLAIM_TYPES:
        assert f"'{ct}'" in sql_str
