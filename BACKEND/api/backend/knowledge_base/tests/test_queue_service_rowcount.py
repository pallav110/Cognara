"""
Unit tests for queue_service.py bulk_add_questions rowcount return value.
"""

from unittest.mock import AsyncMock, MagicMock
import pytest

from knowledge_base.hitl.queue_service import bulk_add_questions


@pytest.mark.asyncio
async def test_bulk_add_questions_empty_list():
    """Verify bulk_add_questions returns 0 for an empty list."""
    mock_db = AsyncMock()
    count = await bulk_add_questions(mock_db, [])
    assert count == 0


@pytest.mark.asyncio
async def test_bulk_add_questions_returns_rowcount():
    """Verify bulk_add_questions returns res.rowcount when rowcount is an integer."""
    mock_db = AsyncMock()
    mock_res = MagicMock()
    mock_res.rowcount = 2
    mock_db.execute.return_value = mock_res

    questions = [
        {"question_id": "q1", "company_code": "COMP", "connection_id": 1, "run_id": "r1", "payload_json": "{}"},
        {"question_id": "q2", "company_code": "COMP", "connection_id": 1, "run_id": "r1", "payload_json": "{}"},
        {"question_id": "q3", "company_code": "COMP", "connection_id": 1, "run_id": "r1", "payload_json": "{}"},
    ]

    # 3 attempted, but res.rowcount is 2 (e.g. 1 duplicate ignored)
    count = await bulk_add_questions(mock_db, questions)
    assert count == 2


@pytest.mark.asyncio
async def test_bulk_add_questions_returns_zero_when_all_duplicates():
    """Verify bulk_add_questions returns 0 when all questions are duplicates (rowcount = 0)."""
    mock_db = AsyncMock()
    mock_res = MagicMock()
    mock_res.rowcount = 0
    mock_db.execute.return_value = mock_res

    questions = [
        {"question_id": "q1", "company_code": "COMP", "connection_id": 1, "run_id": "r1", "payload_json": "{}"},
    ]

    count = await bulk_add_questions(mock_db, questions)
    assert count == 0
