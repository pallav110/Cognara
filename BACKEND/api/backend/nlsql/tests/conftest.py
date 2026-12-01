"""Shared fixtures for nlsql tests.

All tests run without live services (LLM / Qdrant / MySQL / Redis).
External calls are patched via AsyncMock / MagicMock.
"""
import math
import pytest
from unittest.mock import AsyncMock, MagicMock, patch
from sqlalchemy import create_engine, text
from sqlalchemy.pool import StaticPool

pytest_plugins = ("pytest_asyncio",)

# ---------------------------------------------------------------------------
# Core identity constants
# ---------------------------------------------------------------------------
TEST_CONNECTION_ID = 1
TEST_COMPANY_CODE = "test_company"
TEST_USER_ID = 1

# ---------------------------------------------------------------------------
# Minimal state factories
# ---------------------------------------------------------------------------

def make_base_state(**overrides) -> dict:
    base = {
        "query": "total revenue by region",
        "connection_id": str(TEST_CONNECTION_ID),
        "company_code": TEST_COMPANY_CODE,
        "user_id": str(TEST_USER_ID),
        "db_session_id": 1,
        "chat_history": [],
        "replan_count": 0,
        "sql_retry_count": 0,
        "reflection_count": 0,
        "grounded_tables": ["orders"],
        "available_tables": ["orders", "customers"],
        "structured_intent": {
            "metric": "total revenue",
            "dimensions": ["region"],
            "filters": [],
            "time_range": "",
            "key_entities": ["orders"],
            "complexity": "simple",
            "is_ambiguous": False,
            "clarification_question": "",
        },
        "intent_classification": {
            "intent": "data_query",
            "is_data_query": True,
            "is_meta": False,
            "is_conversational": False,
            "is_learning": False,
            "is_company_query": False,
            "is_platform_query": False,
            "follow_up_type": "new",
            "meta_route": "",
            "complexity": "simple",
            "needs_clarification": False,
        },
        "follow_up_type": "new",
        "meta_route": "",
        "assembled_context": "",
        "schema_agent_result": {
            "orders": {
                "ddl": "CREATE TABLE orders (order_id INT, order_amount DECIMAL, region VARCHAR(50))",
                "columns": [
                    {"column": "order_id", "datatype": "INT"},
                    {"column": "order_amount", "datatype": "DECIMAL"},
                    {"column": "region", "datatype": "VARCHAR"},
                ],
                "derived_logic": [],
            }
        },
        "kb_agent_result": {
            "joins": [],
            "metrics": [],
            "constraints": [],
            "business_rules": [],
            "mandatory_filters": [],
            "kpis": [],
        },
        "feedback_agent_result": [],
        "merge_conflicts": [],
        "generated_sql": "",
        "validation_passed": False,
        "validation_errors": [],
        "query_result": [],
        "rows_count": 0,
        "execution_error": None,
        "response_type": "answer",
        "chart_spec": None,
        "final_response": "",
        "response_mode": "data",
    }
    base.update(overrides)
    return base


# ---------------------------------------------------------------------------
# LLM mock returning arbitrary JSON content
# ---------------------------------------------------------------------------

def make_llm_mock(content: str):
    mock = MagicMock()
    msg = MagicMock()
    msg.content = content
    mock.ainvoke = AsyncMock(return_value=msg)

    async def _astream(*_args, **_kwargs):
        chunk = MagicMock()
        chunk.content = content
        yield chunk

    mock.astream = _astream
    return mock


# ---------------------------------------------------------------------------
# SQLite in-memory DB fixture (mirrors nlsql.agent_core conftest pattern)
# ---------------------------------------------------------------------------

@pytest.fixture
def sqlite_engine():
    engine = create_engine(
        "sqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
        future=True,
    )
    with engine.connect() as conn:
        conn.execute(text(
            "CREATE TABLE orders (order_id INTEGER, order_amount REAL, "
            "region TEXT, status TEXT, order_date TEXT)"
        ))
        conn.execute(text(
            "INSERT INTO orders VALUES (1, 99.99, 'EMEA', 'confirmed', '2026-01-15'),"
            "(2, 149.50, 'APAC', 'shipped', '2026-01-16')"
        ))
        conn.execute(text(
            "CREATE TABLE customers (customer_id INTEGER, customer_name TEXT, region TEXT)"
        ))
        conn.execute(text(
            "INSERT INTO customers VALUES (101, 'Alice', 'EMEA'), (102, 'Bob', 'APAC')"
        ))
        conn.commit()
    return engine


@pytest.fixture
def mock_connection_pool(sqlite_engine):
    from core.connection_pool import connection_pool
    with patch.object(connection_pool, "pools", {TEST_CONNECTION_ID: {"pool": sqlite_engine}}):
        yield sqlite_engine


# ---------------------------------------------------------------------------
# LangChain DB mock (schema / dialect)
# ---------------------------------------------------------------------------

@pytest.fixture
def mock_langchain_db():
    db = MagicMock()
    db.dialect = "sqlite"
    db.get_usable_table_names.return_value = ["orders", "customers"]
    return db


@pytest.fixture
def patch_langchain_db(mock_langchain_db):
    with patch("nlsql.agent_core.tools.get_langchain_db", return_value=mock_langchain_db):
        yield mock_langchain_db


# ---------------------------------------------------------------------------
# SSE event capture (adispatch_custom_event no-op)
# ---------------------------------------------------------------------------

@pytest.fixture
def capture_events():
    """Capture adispatch_custom_event calls without raising."""
    events = []
    async def _capture(name, payload=None):
        events.append({"name": name, "payload": payload or {}})
    with patch("langchain_core.callbacks.manager.adispatch_custom_event", side_effect=_capture):
        yield events
