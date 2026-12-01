import math
import pytest
from unittest.mock import AsyncMock, MagicMock, patch
from sqlalchemy import create_engine, text
from sqlalchemy.pool import StaticPool

from nlsql.agent_core.tests.synthetic_kb import COMPANY_CODE, build_synthetic_kb
from core.connection_pool import connection_pool

# Make all async test functions in this directory run under asyncio automatically
# (requires pytest-asyncio >= 0.21)
pytest_plugins = ("pytest_asyncio",)

TEST_CONNECTION_ID = 1
TEST_USER_ID = 1


# ---------------------------------------------------------------------------
# Synthetic Qdrant fixtures
# ---------------------------------------------------------------------------

@pytest.fixture
def synthetic_kb_client():
    """In-memory QdrantClient pre-populated with all 7 KB record types."""
    return build_synthetic_kb(COMPANY_CODE)


@pytest.fixture
def mock_qdrant(synthetic_kb_client):
    """Patches get_qdrant_client in kb_adapter to return the synthetic in-memory client.

    Patches the name as imported in kb_adapter (not services.vector_db) so that
    the real KBAdapter code runs against a real-but-synthetic Qdrant instance.
    """
    with patch("nlsql.agent_core.kb_adapter.get_qdrant_client", return_value=synthetic_kb_client):
        yield synthetic_kb_client


@pytest.fixture
def mock_gemini():
    """Patches get_gemini_embeddings to return a unit vector — no Gemini API call needed.

    The unit vector has cosine similarity 1.0 with the stored unit vectors, so all
    filter-matching records are returned by Qdrant's dense prefetch.
    """
    unit_vec = [1.0 / math.sqrt(768)] * 768
    with patch("nlsql.agent_core.kb_adapter.get_gemini_embeddings", return_value=[unit_vec]):
        yield unit_vec


# ---------------------------------------------------------------------------
# Schema / DDL fixtures
# ---------------------------------------------------------------------------

TEST_DDL = (
    "CREATE TABLE orders (\n"
    "    order_id INT PRIMARY KEY,\n"
    "    customer_id INT,\n"
    "    order_amount DECIMAL(10,2),\n"
    "    status VARCHAR(50),\n"
    "    order_date DATE,\n"
    "    discount DECIMAL(5,4)\n"
    ");\n"
    "CREATE TABLE customers (\n"
    "    customer_id INT PRIMARY KEY,\n"
    "    customer_name VARCHAR(100),\n"
    "    email VARCHAR(100)\n"
    ");"
)


@pytest.fixture
def test_ddl():
    return TEST_DDL


@pytest.fixture
def mock_schema_cache(test_ddl):
    """Patches get_cached_table_schema and get_langchain_db in executor so that
    no real database connection is needed during schema retrieval."""
    with patch(
        "nlsql.agent_core.nodes.executor.get_cached_table_schema",
        new=AsyncMock(return_value=test_ddl),
    ), patch(
        "nlsql.agent_core.nodes.executor.get_langchain_db",
        return_value=MagicMock(),
    ):
        yield test_ddl


# ---------------------------------------------------------------------------
# Sparse vector fixture (BM25 bypass)
# ---------------------------------------------------------------------------

@pytest.fixture
def mock_sparse():
    """Patches _get_sparse_vector to return handcrafted sparse vectors.

    This enables the hybrid RRF code path in get_tables / get_query_patterns
    without requiring fastembed to be installed.

    The returned indices/values match the sparse tokens stored in the synthetic
    KB records (e.g., index 1 with value 0.8 appears in multiple records),
    so both the dense and sparse prefetches will return results for RRF fusion.
    """
    sparse_indices = [1, 5, 10]
    sparse_values = [0.8, 0.5, 0.3]
    with patch(
        "nlsql.agent_core.kb_adapter._get_sparse_vector",
        return_value=(sparse_indices, sparse_values),
    ):
        yield sparse_indices, sparse_values


# ---------------------------------------------------------------------------
# Connection pool fixture (SQLite in-memory with test data)
# ---------------------------------------------------------------------------

@pytest.fixture
def mock_connection_pool():
    """Replaces connection_pool.pools with an in-memory SQLite engine.

    The engine contains the same tables / rows as TEST_DDL so that
    response_synthesizer can execute generated SQL without a real database.
    """
    # StaticPool forces all engine.connect() calls to reuse the same underlying
    # DBAPI connection, so data inserted in this fixture is visible to the
    # response_synthesizer's connect() call (plain in-memory SQLite creates a
    # fresh empty DB for every new connection).
    engine = create_engine(
        "sqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
        future=True,
    )
    with engine.connect() as conn:
        conn.execute(text(
            "CREATE TABLE orders ("
            "order_id INTEGER, customer_id INTEGER, "
            "order_amount REAL, status TEXT, order_date TEXT, discount REAL"
            ")"
        ))
        conn.execute(text(
            "INSERT INTO orders VALUES "
            "(1, 101, 99.99, 'confirmed', '2026-01-15', 0.0),"
            "(2, 102, 149.50, 'shipped',  '2026-01-16', 0.1)"
        ))
        conn.execute(text(
            "CREATE TABLE customers ("
            "customer_id INTEGER, customer_name TEXT, email TEXT"
            ")"
        ))
        conn.execute(text(
            "INSERT INTO customers VALUES "
            "(101, 'Alice Smith', 'alice@example.com'),"
            "(102, 'Bob Jones',   'bob@example.com')"
        ))
        conn.commit()

    with patch.object(
        connection_pool,
        "pools",
        {TEST_CONNECTION_ID: {"pool": engine}},
    ):
        yield engine
