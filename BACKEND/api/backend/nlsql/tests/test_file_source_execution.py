import sys
from pathlib import Path
from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase
from unittest.mock import AsyncMock, patch


BACKEND_ROOT = Path(__file__).resolve().parents[2]
if str(BACKEND_ROOT) not in sys.path:
    sys.path.insert(0, str(BACKEND_ROOT))

from nlsql.post_graph import executer


class FileSourceExecutionTest(IsolatedAsyncioTestCase):
    async def test_executer_dispatches_file_source_to_bounded_duckdb_executor(self):
        connection = SimpleNamespace(type="excel", statement_timeout_ms=7_000)
        state = {"generated_sql": "SELECT amount FROM sales", "connection_id": "77"}

        with (
            patch.object(executer.connection_pool, "pools", {}),
            patch.object(
                executer,
                "_resolve_file_source_connection",
                new=AsyncMock(return_value=connection),
            ),
            patch.object(executer, "source_from_connection", return_value={"type": "excel", "file_path": "/safe/file.csv"}),
            patch.object(executer, "execute_file_query") as execute_query,
            patch.object(
                executer.asyncio,
                "to_thread",
                new=AsyncMock(return_value=[{"amount": 42}]),
            ) as to_thread,
            patch.object(executer, "adispatch_custom_event", new=AsyncMock()),
        ):
            result = await executer.executer_node(state)

        self.assertEqual(
            result,
            {
                # Numbers stay numbers. The result used to be stringified
                # ("42"), which made the client sort and aggregate numeric
                # columns as text.
                "query_result": [{"amount": 42}],
                "execution_error": None,
                "raw_execution_error": None,
                "rows_count": 1,
            },
        )
        to_thread.assert_awaited_once_with(
            execute_query,
            "SELECT amount FROM sales",
            {"type": "excel", "file_path": "/safe/file.csv"},
            7,
        )
