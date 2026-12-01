import sys
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

from fastapi import HTTPException


BACKEND_ROOT = Path(__file__).resolve().parents[2]
if str(BACKEND_ROOT) not in sys.path:
    sys.path.insert(0, str(BACKEND_ROOT))

from models import ChatSession, Connection
from nlsql.agent_core.memory import ensure_session, persist_user_turn


def _connection(connection_id=11, *, company="ACME", database="maven", schema="public"):
    return Connection(
        id=connection_id,
        user_id=7,
        company_code=company,
        type="postgresql",
        connection_name="Source",
        host="localhost",
        port=5432,
        database=database,
        schema_name=schema,
        username="user",
        encrypted_password="secret",
    )


def _session(session_id=5213, *, user_id=7, connection_id=11, company="ACME",
             database="maven", schema="public", status="ready"):
    return ChatSession(
        id=session_id,
        user_id=user_id,
        connection_id=connection_id,
        company_code=company,
        database_name=database,
        schema_name=schema,
        scope_status=status,
        session_name="Session",
    )


def _db_returning(value):
    db = MagicMock()
    db.execute = AsyncMock()
    db.commit = AsyncMock()
    db.rollback = AsyncMock()
    db.flush = AsyncMock()
    db.refresh = AsyncMock()
    result = MagicMock()
    result.scalar_one_or_none.return_value = value
    db.execute.return_value = result
    return db


class SessionScopeTest(unittest.IsolatedAsyncioTestCase):
    async def test_matching_existing_session_returns_authoritative_session(self):
        session = _session()
        db = _db_returning(session)

        resolved = await ensure_session(
            user_id=7,
            company_code="ACME",
            connection=_connection(),
            session_id="5213",
            db=db,
        )

        self.assertIs(resolved, session)
        db.add.assert_not_called()

    async def test_cross_connection_is_409_and_never_creates(self):
        db = _db_returning(_session(connection_id=22))

        with self.assertRaises(HTTPException) as raised:
            await ensure_session(
                user_id=7,
                company_code="ACME",
                connection=_connection(connection_id=11),
                session_id=5213,
                db=db,
            )

        self.assertEqual(raised.exception.status_code, 409)
        db.add.assert_not_called()
        db.commit.assert_not_awaited()

    async def test_inaccessible_or_invalid_supplied_session_is_404(self):
        for supplied in ("missing", 9999):
            with self.subTest(session_id=supplied):
                db = _db_returning(None)
                with self.assertRaises(HTTPException) as raised:
                    await ensure_session(
                        user_id=7,
                        company_code="ACME",
                        connection=_connection(),
                        session_id=supplied,
                        db=db,
                    )
                self.assertEqual(raised.exception.status_code, 404)
                db.add.assert_not_called()

    async def test_company_schema_drift_and_quarantine_are_blocked(self):
        cases = (
            (_session(company="OTHER"), "company"),
            (_session(database="olist"), "database"),
            (_session(schema="tenant2"), "schema"),
            (_session(status="mixed"), "mixed"),
        )
        for session, _label in cases:
            with self.subTest(scope=_label):
                db = _db_returning(session)
                with self.assertRaises(HTTPException) as raised:
                    await ensure_session(
                        user_id=7,
                        company_code="ACME",
                        connection=_connection(),
                        session_id=5213,
                        db=db,
                    )
                self.assertEqual(raised.exception.status_code, 409)

    async def test_new_session_captures_server_scope(self):
        db = _db_returning(None)
        connection = _connection()

        async def flush():
            db.add.call_args.args[0].id = 6000

        db.flush.side_effect = flush
        session = await ensure_session(
            user_id=7,
            company_code="ACME",
            connection=connection,
            session_id=None,
            db=db,
        )

        self.assertEqual(session.id, 6000)
        self.assertEqual(session.connection_id, 11)
        self.assertEqual(session.company_code, "ACME")
        self.assertEqual(session.database_name, "maven")
        self.assertEqual(session.schema_name, "public")
        self.assertEqual(session.scope_status, "ready")

    async def test_user_message_uses_parent_session_connection(self):
        session = _session(connection_id=11)
        db = _db_returning(None)

        with patch("nlsql.agent_core.memory.log_chat_history_debug"):
            await persist_user_turn(session, "revenue", db)

        row = db.add.call_args.args[0]
        self.assertEqual(row.session_id, 5213)
        self.assertEqual(row.connection_id, 11)

    async def test_group_pending_metakb_can_persist_user_turn(self):
        session = _session(connection_id=None)
        session.group_id = 10
        session.scope_status = "pending_metakb"
        db = _db_returning(None)

        with patch("nlsql.agent_core.memory.log_chat_history_debug"):
            await persist_user_turn(session, "hello", db)

        row = db.add.call_args.args[0]
        self.assertEqual(row.session_id, 5213)
        self.assertIsNone(row.connection_id)


if __name__ == "__main__":
    unittest.main()
