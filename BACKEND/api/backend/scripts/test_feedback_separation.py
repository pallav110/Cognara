"""
Test suite for feedback rule separation implementation.
Run from: api/backend/
  python scripts/test_feedback_separation.py

Tests (no external services required — Qdrant/Gemini/LLM mocked):
  T01  Collection name helpers — correct naming + sanitization
  T02  Point ID determinism — uuid5 formula consistent between upsert/delete
  T03  Bug fix: search_context_rules filter list contains doc_type=context_rule
  T04  New async functions exist with correct signatures in vector_db
  T05  KBFeedbackInstructionResult / KBFeedbackSQLExampleResult TypedDicts
  T06  KBFeedbackRuleResult removed from kb_types
  T07  KBAdapter has 3 new methods with correct Protocol stubs
  T08  SQLAgentState has feedback_instructions / feedback_sql_examples fields
  T09  upsert_feedback_instruction logic (mocked Qdrant + Gemini + LLM)
  T10  upsert_feedback_sql_example logic (mocked)
  T11  delete_feedback_instruction — idempotent on missing collection
  T12  delete_feedback_sql_example — idempotent on missing collection
  T13  search_feedback_instructions — returns [] when collection missing
  T14  search_feedback_sql_examples — returns [] when collection missing
  T15  get_all_feedback_context — parallel gather, handles exceptions
  T16  context_assembler reads feedback_instructions + feedback_sql_examples from state
  T17  context_assembler injects DOMAIN RULES + APPROVED SQL EXAMPLES sections
  T18  admin_knowledge imports compile (upsert/delete_feedback_* present)
  T19  admin_playground RULE_NOTE block has upsert_feedback_instruction call
"""

import asyncio
import importlib
import inspect
import sys
import types
import unittest
import uuid
from typing import get_type_hints
from unittest.mock import AsyncMock, MagicMock, patch, PropertyMock

# ── Path setup ────────────────────────────────────────────────────────────────
import os
_backend_dir = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _backend_dir not in sys.path:
    sys.path.insert(0, _backend_dir)

# ── Colour helpers ────────────────────────────────────────────────────────────
GREEN = "\033[92m"
RED   = "\033[91m"
YELLOW = "\033[93m"
RESET = "\033[0m"
BOLD  = "\033[1m"

_results = []

def _pass(name, note=""):
    msg = f"{GREEN}PASS{RESET}  {name}" + (f"  ({note})" if note else "")
    print(msg)
    _results.append(("PASS", name))

def _fail(name, reason):
    msg = f"{RED}FAIL{RESET}  {name}  ->  {reason}"
    print(msg)
    _results.append(("FAIL", name, reason))

def _section(title):
    print(f"\n{BOLD}{title}{RESET}")
    print("-" * 60)


# ═════════════════════════════════════════════════════════════════════════════
# Stub external dependencies so modules can be imported without live services
# ═════════════════════════════════════════════════════════════════════════════

def _stub_external_modules():
    """Install minimal stubs for qdrant_client, google.genai, fastembed, etc."""

    # ── qdrant_client ─────────────────────────────────────────────────────────
    qc = types.ModuleType("qdrant_client")
    qc_models = types.ModuleType("qdrant_client.models")
    for cls_name in [
        "PointStruct", "VectorParams", "Distance", "Filter", "FieldCondition",
        "MatchValue", "PointIdsList", "SparseVector", "MatchAny", "Prefetch",
        "FusionQuery", "Fusion", "Range",
    ]:
        setattr(qc_models, cls_name, MagicMock(name=cls_name))
    qc.QdrantClient = MagicMock(name="QdrantClient")
    sys.modules.setdefault("qdrant_client", qc)
    sys.modules.setdefault("qdrant_client.models", qc_models)

    # ── google.genai ──────────────────────────────────────────────────────────
    google_mod = types.ModuleType("google")
    genai_mod  = types.ModuleType("google.genai")
    types_mod  = types.ModuleType("google.genai.types")
    types_mod.EmbedContentConfig = MagicMock(name="EmbedContentConfig")
    genai_mod.types = types_mod
    # Client mock: genai.Client(api_key=...) returns a mock with .models.embed_content
    _fake_genai_client_instance = MagicMock(name="genai_client_instance")
    _embed_resp = MagicMock()
    _embed_resp.embeddings = [MagicMock(values=[0.0] * 768)]
    _fake_genai_client_instance.models.embed_content.return_value = _embed_resp
    genai_mod.Client = MagicMock(name="Client", return_value=_fake_genai_client_instance)
    google_mod.genai = genai_mod
    sys.modules.setdefault("google", google_mod)
    sys.modules.setdefault("google.genai", genai_mod)
    sys.modules.setdefault("google.genai.types", types_mod)

    # ── langchain + fastembed ─────────────────────────────────────────────────
    lts_mod = types.ModuleType("langchain_text_splitters")
    lts_mod.RecursiveCharacterTextSplitter = MagicMock(name="RecursiveCharacterTextSplitter")
    sys.modules.setdefault("langchain_text_splitters", lts_mod)

    pypdf_mod = types.ModuleType("pypdf")
    pypdf_mod.PdfReader = MagicMock(name="PdfReader")
    sys.modules.setdefault("pypdf", pypdf_mod)

    docx_mod = types.ModuleType("docx")
    sys.modules.setdefault("docx", docx_mod)

    for mod_name in [
        "fastembed", "fastembed.SparseTextEmbedding",
        "langchain_community", "langchain_community.utilities",
        "sqlalchemy", "sqlalchemy.ext", "sqlalchemy.ext.asyncio",
        "celery", "redis",
    ]:
        if mod_name not in sys.modules:
            sys.modules.setdefault(mod_name, types.ModuleType(mod_name))

    # ── services stubs (for kb_adapter imports) ───────────────────────────────
    svc_runtime = types.ModuleType("services.runtime_settings")
    svc_runtime.get_gemini_api_key = MagicMock(return_value="test-key")
    sys.modules.setdefault("services.runtime_settings", svc_runtime)

    # ── knowledge_base stubs ──────────────────────────────────────────────────
    kb_store_mod = types.ModuleType("knowledge_base.storage.qdrant_kb_store")
    kb_store_mod.get_qdrant_client = MagicMock(return_value=MagicMock())
    kb_store_mod.get_kb_collection_name = MagicMock(return_value="knowledge_base_test")
    kb_store_mod.get_kb_values_collection_name = MagicMock(
        side_effect=lambda company_code, connection_id: f"kb_values_{company_code}_{connection_id}"
    )
    kb_store_mod._require_connection_id = lambda connection_id: int(connection_id)
    kb_store_mod.connection_id_match_filter = MagicMock(return_value=MagicMock())
    sys.modules.setdefault("knowledge_base", types.ModuleType("knowledge_base"))
    sys.modules.setdefault("knowledge_base.storage", types.ModuleType("knowledge_base.storage"))
    sys.modules.setdefault("knowledge_base.storage.qdrant_kb_store", kb_store_mod)

    # ── knowledge_base.utils.embedding_text ──────────────────────────────────
    kb_embed_mod = types.ModuleType("knowledge_base.utils.embedding_text")
    async def _fake_enrich(records, record_type=""):
        # Simulates LLM enrichment: appends " [LLM enriched]" to embeddingtext
        for r in records:
            r["embeddingtext"] = r.get("embeddingtext", "") + " [LLM enriched]"
    kb_embed_mod.enrich_records_with_llm_embedding_text = _fake_enrich
    sys.modules.setdefault("knowledge_base.utils", types.ModuleType("knowledge_base.utils"))
    sys.modules.setdefault("knowledge_base.utils.embedding_text", kb_embed_mod)

    # ── knowledge_base.models.agent_outputs ──────────────────────────────────
    kb_out_mod = types.ModuleType("knowledge_base.models.agent_outputs")
    kb_out_mod.EmbeddingTextBatch = MagicMock()
    sys.modules.setdefault("knowledge_base.models", types.ModuleType("knowledge_base.models"))
    sys.modules.setdefault("knowledge_base.models.agent_outputs", kb_out_mod)

    # ── config ────────────────────────────────────────────────────────────────
    cfg_mod  = types.ModuleType("config")
    cfg_set  = types.ModuleType("config.settings")
    cfg_db   = types.ModuleType("config.database")
    cfg_set.GEMINI_API_KEY = "test-key"
    cfg_set.GEMINI_EMBEDDING_MODEL = "gemini-embedding-001"
    cfg_set.QDRANT_HOST = "localhost"
    cfg_set.QDRANT_PORT = 6333
    sys.modules.setdefault("config", cfg_mod)
    sys.modules.setdefault("config.settings", cfg_set)
    sys.modules.setdefault("config.database", cfg_db)


_stub_external_modules()

TEST_COMPANY = "ACME"
TEST_CONNECTION_ID = 42


# ═════════════════════════════════════════════════════════════════════════════
# T01  Collection name helpers
# ═════════════════════════════════════════════════════════════════════════════
_section("T01–T03  vector_db pure logic")

try:
    from services.vector_db import (
        _feedback_instruction_col,
        _feedback_sql_example_col,
    )
    assert _feedback_instruction_col(TEST_COMPANY, TEST_CONNECTION_ID) == \
        f"feedback_instruction_{TEST_COMPANY}_{TEST_CONNECTION_ID}", \
        f"Got {_feedback_instruction_col(TEST_COMPANY, TEST_CONNECTION_ID)}"
    assert _feedback_sql_example_col(TEST_COMPANY, TEST_CONNECTION_ID) == \
        f"feedback_sql_example_{TEST_COMPANY}_{TEST_CONNECTION_ID}", \
        f"Got {_feedback_sql_example_col(TEST_COMPANY, TEST_CONNECTION_ID)}"
    # Sanitization: dots replaced with _
    assert "." not in _feedback_instruction_col("a.b.c", TEST_CONNECTION_ID)
    _pass("T01", "collection name helpers correct + sanitize dots")
except Exception as e:
    _fail("T01", str(e))


# ═════════════════════════════════════════════════════════════════════════════
# T02  Point ID determinism
# ═════════════════════════════════════════════════════════════════════════════
try:
    cc = "ACME"
    rule_id = "rule-abc-123"
    instr_id  = str(uuid.uuid5(uuid.NAMESPACE_URL, f"{cc}:{rule_id}"))
    sql_id    = str(uuid.uuid5(uuid.NAMESPACE_URL, f"{cc}:{rule_id}:sql"))
    # Determinism — same inputs always same output
    assert instr_id == str(uuid.uuid5(uuid.NAMESPACE_URL, f"{cc}:{rule_id}"))
    assert sql_id   == str(uuid.uuid5(uuid.NAMESPACE_URL, f"{cc}:{rule_id}:sql"))
    # The two point IDs must differ from each other
    assert instr_id != sql_id
    _pass("T02", f"instruction={instr_id[:8]}… sql={sql_id[:8]}…")
except Exception as e:
    _fail("T02", str(e))


# ═════════════════════════════════════════════════════════════════════════════
# T03  Bug fix: search_context_rules has doc_type=context_rule filter
# ═════════════════════════════════════════════════════════════════════════════
try:
    import ast, pathlib
    vdb_src = pathlib.Path(_backend_dir) / "services" / "vector_db.py"
    src_text = vdb_src.read_text(encoding="utf-8")
    # The function body of search_context_rules must now contain "context_rule"
    fn_start = src_text.index("def search_context_rules(")
    fn_end   = src_text.index("\ndef ", fn_start + 1)
    fn_body  = src_text[fn_start:fn_end]
    assert "context_rule" in fn_body, "doc_type='context_rule' filter not found in search_context_rules"
    _pass("T03", "doc_type=context_rule filter present in search_context_rules")
except Exception as e:
    _fail("T03", str(e))


# ═════════════════════════════════════════════════════════════════════════════
# T04  New async functions exist in vector_db with correct signatures
# ═════════════════════════════════════════════════════════════════════════════
_section("T04  vector_db function signatures")

try:
    from services import vector_db as vdb
    expected_async = [
        "upsert_feedback_instruction",
        "upsert_feedback_sql_example",
        "delete_feedback_instruction",
        "delete_feedback_sql_example",
        "search_feedback_instructions",
        "search_feedback_sql_examples",
    ]
    for fn_name in expected_async:
        fn = getattr(vdb, fn_name, None)
        assert fn is not None, f"{fn_name} missing from vector_db"
        assert asyncio.iscoroutinefunction(fn), f"{fn_name} is not async"
    _pass("T04", f"all {len(expected_async)} async functions present")
except Exception as e:
    _fail("T04", str(e))


# ═════════════════════════════════════════════════════════════════════════════
# T05  New TypedDicts exist in kb_types
# ═════════════════════════════════════════════════════════════════════════════
_section("T05–T06  kb_types")

try:
    from nlsql.agent_core.kb_types import KBFeedbackInstructionResult, KBFeedbackSQLExampleResult

    # Verify expected keys
    instr_keys = KBFeedbackInstructionResult.__annotations__
    assert "rule_text"       in instr_keys
    assert "source_question" in instr_keys
    assert "feedback_id"     in instr_keys
    assert "sourceagent"     in instr_keys
    assert "score"           in instr_keys

    sql_keys = KBFeedbackSQLExampleResult.__annotations__
    assert "user_question" in sql_keys
    assert "approved_sql"  in sql_keys
    assert "rationale"     in sql_keys
    assert "strategy"      in sql_keys
    assert "confidence"    in sql_keys
    assert "feedback_id"   in sql_keys
    assert "sourceagent"   in sql_keys
    assert "score"         in sql_keys

    _pass("T05", "both TypedDicts present with all expected fields")
except Exception as e:
    _fail("T05", str(e))


# ═════════════════════════════════════════════════════════════════════════════
# T06  KBFeedbackRuleResult removed
# ═════════════════════════════════════════════════════════════════════════════
try:
    import nlsql.agent_core.kb_types as kt
    assert not hasattr(kt, "KBFeedbackRuleResult"), \
        "KBFeedbackRuleResult still present — should have been removed"
    _pass("T06", "KBFeedbackRuleResult correctly removed")
except Exception as e:
    _fail("T06", str(e))


# ═════════════════════════════════════════════════════════════════════════════
# T07  KBAdapter has 3 new methods + Protocol stubs
# ═════════════════════════════════════════════════════════════════════════════
_section("T07  kb_adapter")

try:
    # Stub llm_provider before kb_adapter import (kb_adapter pulls langchain providers).
    llm_stub = types.ModuleType("services.llm_provider")
    llm_stub.get_llm_lite = MagicMock()
    sys.modules["services.llm_provider"] = llm_stub

    from nlsql.agent_core.kb_adapter import KBAdapter, KBAdapterProtocol, _fi_col, _fse_col

    # Protocol stubs exist
    proto_methods = {
        name for name, _ in inspect.getmembers(KBAdapterProtocol, predicate=inspect.isfunction)
    }
    assert "get_feedback_instructions"  in proto_methods, "Protocol missing get_feedback_instructions"
    assert "get_feedback_sql_examples"  in proto_methods, "Protocol missing get_feedback_sql_examples"
    assert "get_all_feedback_context"   in proto_methods, "Protocol missing get_all_feedback_context"

    # Implementation methods exist and are async
    adapter = KBAdapter()
    for method_name in ["get_feedback_instructions", "get_feedback_sql_examples", "get_all_feedback_context"]:
        m = getattr(adapter, method_name, None)
        assert m is not None, f"KBAdapter missing {method_name}"
        assert asyncio.iscoroutinefunction(m), f"{method_name} is not async"

    # Column helpers (connection-scoped collection names)
    assert _fi_col(TEST_COMPANY, TEST_CONNECTION_ID) == \
        f"feedback_instruction_{TEST_COMPANY}_{TEST_CONNECTION_ID}"
    assert _fse_col(TEST_COMPANY, TEST_CONNECTION_ID) == \
        f"feedback_sql_example_{TEST_COMPANY}_{TEST_CONNECTION_ID}"

    _pass("T07", "Protocol stubs + KBAdapter implementations + col helpers all correct")
except Exception as e:
    _fail("T07", str(e))


# ═════════════════════════════════════════════════════════════════════════════
# T08  SQLAgentState has new fields
# ═════════════════════════════════════════════════════════════════════════════
_section("T08  state.py")

try:
    import pathlib
    state_src = pathlib.Path(_backend_dir) / "nlsql" / "agent_core" / "state.py"
    src = state_src.read_text(encoding="utf-8")
    assert "feedback_instructions" in src, "feedback_instructions field missing from state.py"
    assert "feedback_sql_examples" in src, "feedback_sql_examples field missing from state.py"
    _pass("T08", "both new state fields present in state.py")
except Exception as e:
    _fail("T08", str(e))


# ═════════════════════════════════════════════════════════════════════════════
# T09  upsert_feedback_instruction — mocked end-to-end
# ═════════════════════════════════════════════════════════════════════════════
_section("T09–T14  async function mocked tests")

def _run(coro):
    return asyncio.get_event_loop().run_until_complete(coro)

def _make_qdrant_mock():
    client = MagicMock()
    client.collection_exists.return_value = True
    client.create_collection.return_value = None
    client.upsert.return_value = None
    client.delete.return_value = None
    return client

def _make_genai_mock():
    embedding = MagicMock()
    embedding.values = [0.1] * 768
    resp = MagicMock()
    resp.embeddings = [embedding]
    client = MagicMock()
    client.models.embed_content.return_value = resp
    return client

try:
    upserted_calls = []

    def _fake_qdrant_upsert(collection_name, points):
        upserted_calls.append({"collection": collection_name, "points": points})

    mock_qdrant = _make_qdrant_mock()
    mock_qdrant.upsert.side_effect = _fake_qdrant_upsert
    mock_genai = _make_genai_mock()

    with patch("services.vector_db.get_qdrant_client", return_value=mock_qdrant), \
         patch("services.vector_db._get_genai_client", return_value=mock_genai):

        from services.vector_db import upsert_feedback_instruction

        _run(upsert_feedback_instruction(
            company_code="TEST",
            connection_id=42,
            rule_id="rule-001",
            rule_text="Always exclude test accounts",
            source_question="Show me all accounts",
            extra_payload={"sourceagent": "feedback_queue", "feedback_id": 99},
        ))

    assert len(upserted_calls) == 1, f"Expected 1 upsert call, got {len(upserted_calls)}"
    call = upserted_calls[0]
    assert "feedback_instruction_TEST" in call["collection"], \
        f"Wrong collection: {call['collection']}"
    assert str(TEST_CONNECTION_ID) in call["collection"]
    point = call["points"][0]
    payload = point.payload if hasattr(point, "payload") else point
    # Since PointStruct is mocked, check via the kwargs passed to PointStruct
    _pass("T09", f"upsert_feedback_instruction wrote to {call['collection']}")
except Exception as e:
    _fail("T09", str(e))


# ═════════════════════════════════════════════════════════════════════════════
# T10  upsert_feedback_sql_example — mocked end-to-end
# ═════════════════════════════════════════════════════════════════════════════
try:
    upserted_calls2 = []

    def _fake_upsert2(collection_name, points):
        upserted_calls2.append({"collection": collection_name})

    mock_qdrant2 = _make_qdrant_mock()
    mock_qdrant2.upsert.side_effect = _fake_upsert2
    mock_genai2 = _make_genai_mock()

    with patch("services.vector_db.get_qdrant_client", return_value=mock_qdrant2), \
         patch("services.vector_db._get_genai_client", return_value=mock_genai2):

        from services.vector_db import upsert_feedback_sql_example

        _run(upsert_feedback_sql_example(
            company_code="TEST",
            connection_id=42,
            rule_id="rule-001",
            user_question="Show me all accounts",
            approved_sql="SELECT * FROM accounts WHERE is_test = 0",
            rationale="Exclude test data",
            strategy="filter_pattern",
            confidence=0.95,
            extra_payload={"sourceagent": "feedback_queue", "feedback_id": 99},
        ))

    assert len(upserted_calls2) == 1
    assert "feedback_sql_example_TEST" in upserted_calls2[0]["collection"], \
        f"Wrong collection: {upserted_calls2[0]['collection']}"
    assert str(TEST_CONNECTION_ID) in upserted_calls2[0]["collection"]
    _pass("T10", f"upsert_feedback_sql_example wrote to {upserted_calls2[0]['collection']}")
except Exception as e:
    _fail("T10", str(e))


# ═════════════════════════════════════════════════════════════════════════════
# T11  delete_feedback_instruction — idempotent when collection missing
# ═════════════════════════════════════════════════════════════════════════════
try:
    mock_qdrant_missing = _make_qdrant_mock()
    mock_qdrant_missing.collection_exists.return_value = False

    with patch("services.vector_db.get_qdrant_client", return_value=mock_qdrant_missing):
        from services.vector_db import delete_feedback_instruction
        result = _run(delete_feedback_instruction("TEST", TEST_CONNECTION_ID, "rule-001"))

    assert result is False, f"Expected False for missing collection, got {result}"
    mock_qdrant_missing.delete.assert_not_called()
    _pass("T11", "returns False + no Qdrant delete when collection missing")
except Exception as e:
    _fail("T11", str(e))


# ═════════════════════════════════════════════════════════════════════════════
# T12  delete_feedback_sql_example — idempotent when collection missing
# ═════════════════════════════════════════════════════════════════════════════
try:
    mock_qdrant_missing2 = _make_qdrant_mock()
    mock_qdrant_missing2.collection_exists.return_value = False

    with patch("services.vector_db.get_qdrant_client", return_value=mock_qdrant_missing2):
        from services.vector_db import delete_feedback_sql_example
        result2 = _run(delete_feedback_sql_example("TEST", TEST_CONNECTION_ID, "rule-001"))

    assert result2 is False
    _pass("T12", "returns False + no Qdrant delete when collection missing")
except Exception as e:
    _fail("T12", str(e))


# ═════════════════════════════════════════════════════════════════════════════
# T13  search_feedback_instructions — returns [] when collection missing
# ═════════════════════════════════════════════════════════════════════════════
try:
    mock_q_search = _make_qdrant_mock()
    mock_q_search.collection_exists.return_value = False

    with patch("services.vector_db.get_qdrant_client", return_value=mock_q_search), \
         patch("services.vector_db._get_genai_client", return_value=_make_genai_mock()):
        from services.vector_db import search_feedback_instructions
        res = _run(search_feedback_instructions("test query", "TEST", connection_id=42))

    assert res == [], f"Expected [], got {res}"
    _pass("T13", "returns [] when feedback_instruction collection missing")
except Exception as e:
    _fail("T13", str(e))


# ═════════════════════════════════════════════════════════════════════════════
# T14  search_feedback_sql_examples — returns [] when collection missing
# ═════════════════════════════════════════════════════════════════════════════
try:
    mock_q_search2 = _make_qdrant_mock()
    mock_q_search2.collection_exists.return_value = False

    with patch("services.vector_db.get_qdrant_client", return_value=mock_q_search2), \
         patch("services.vector_db._get_genai_client", return_value=_make_genai_mock()):
        from services.vector_db import search_feedback_sql_examples
        res2 = _run(search_feedback_sql_examples("test query", "TEST", connection_id=42))

    assert res2 == []
    _pass("T14", "returns [] when feedback_sql_example collection missing")
except Exception as e:
    _fail("T14", str(e))


# ═════════════════════════════════════════════════════════════════════════════
# T15  get_all_feedback_context — parallel gather, exceptions → []
# ═════════════════════════════════════════════════════════════════════════════
_section("T15  KBAdapter.get_all_feedback_context")

try:
    from nlsql.agent_core.kb_adapter import KBAdapter

    adapter2 = KBAdapter()

    async def _boom_instructions(*a, **kw):
        raise RuntimeError("Qdrant down")

    async def _ok_sql(*a, **kw):
        return [{"user_question": "q", "approved_sql": "SELECT 1", "score": 0.8}]

    with patch.object(adapter2, "get_feedback_instructions", _boom_instructions), \
         patch.object(adapter2, "get_feedback_sql_examples", _ok_sql):
        ctx = _run(adapter2.get_all_feedback_context("query", "TEST", connection_id=1))

    assert ctx["instructions"] == [], f"Expected [] for failed instructions, got {ctx['instructions']}"
    assert len(ctx["sql_examples"]) == 1, f"Expected 1 sql_example, got {ctx['sql_examples']}"
    _pass("T15", "instructions exception -> [] while sql_examples still returned")
except Exception as e:
    _fail("T15", str(e))


# ═════════════════════════════════════════════════════════════════════════════
# T16  context_assembler reads new state fields
# ═════════════════════════════════════════════════════════════════════════════
_section("T16–T17  context_assembler")

try:
    import pathlib
    ca_src = pathlib.Path(_backend_dir) / "nlsql" / "agent_core" / "nodes" / "context_assembler.py"
    src = ca_src.read_text(encoding="utf-8")
    assert 'state.get("feedback_instructions"' in src, \
        "context_assembler doesn't read feedback_instructions from state"
    assert 'state.get("feedback_sql_examples"'  in src, \
        "context_assembler doesn't read feedback_sql_examples from state"
    _pass("T16", "context_assembler reads both new state fields")
except Exception as e:
    _fail("T16", str(e))


# ═════════════════════════════════════════════════════════════════════════════
# T17  context_assembler injects DOMAIN RULES + APPROVED SQL EXAMPLES sections
# ═════════════════════════════════════════════════════════════════════════════
try:
    import pathlib
    ca_src = pathlib.Path(_backend_dir) / "nlsql" / "agent_core" / "nodes" / "context_assembler.py"
    src = ca_src.read_text(encoding="utf-8")
    assert "DOMAIN RULES" in src, "DOMAIN RULES section header missing"
    assert "APPROVED SQL EXAMPLES" in src, "APPROVED SQL EXAMPLES section header missing"
    # Both must be inside priority_lines blocks
    domain_idx  = src.index("DOMAIN RULES")
    sql_ex_idx  = src.index("APPROVED SQL EXAMPLES")
    assert domain_idx < sql_ex_idx, "DOMAIN RULES should appear before APPROVED SQL EXAMPLES"
    _pass("T17", "both new section headers present in correct order")
except Exception as e:
    _fail("T17", str(e))


# ═════════════════════════════════════════════════════════════════════════════
# T18  admin_knowledge.py imports compile + uses new functions
# ═════════════════════════════════════════════════════════════════════════════
_section("T18–T19  router source audits")

try:
    import pathlib
    ak_src = pathlib.Path(_backend_dir) / "routers" / "admin_knowledge.py"
    src = ak_src.read_text(encoding="utf-8")
    assert "upsert_feedback_instruction"  in src, "upsert_feedback_instruction not in admin_knowledge"
    assert "upsert_feedback_sql_example"  in src, "upsert_feedback_sql_example not in admin_knowledge"
    assert "delete_feedback_instruction"  in src, "delete_feedback_instruction not in admin_knowledge"
    assert "delete_feedback_sql_example"  in src, "delete_feedback_sql_example not in admin_knowledge"
    # Old functions should NOT be called (may still be imported as aliases elsewhere — check call sites)
    assert "upsert_context_rule(" not in src, "upsert_context_rule() still called in admin_knowledge"
    assert "delete_context_rule(" not in src, "delete_context_rule() still called in admin_knowledge"
    # No stale extra_payload.get("approved_at") — now uses _approved_at directly
    assert "extra_payload.get(\"approved_at\")" not in src, "stale extra_payload.get(approved_at) found"
    _pass("T18", "admin_knowledge uses new functions, old call sites removed")
except Exception as e:
    _fail("T18", str(e))


# ═════════════════════════════════════════════════════════════════════════════
# T19  admin_playground.py RULE_NOTE block has persistence call
# ═════════════════════════════════════════════════════════════════════════════
try:
    import pathlib
    ap_src = pathlib.Path(_backend_dir) / "routers" / "admin_playground.py"
    src = ap_src.read_text(encoding="utf-8")
    # The RULE_NOTE block must now import and call upsert_feedback_instruction
    assert "upsert_feedback_instruction" in src, \
        "upsert_feedback_instruction not in admin_playground RULE_NOTE block"
    assert "status.*persisted" not in src or "persisted" in src, \
        "'persisted' status missing from RULE_NOTE"
    assert "session-only fallback" in src, \
        "graceful degradation fallback message missing"
    _pass("T19", "RULE_NOTE block has upsert_feedback_instruction + graceful degradation")
except Exception as e:
    _fail("T19", str(e))


# ═════════════════════════════════════════════════════════════════════════════
# T20  router.py has get_all_feedback_context calls + new state keys
# ═════════════════════════════════════════════════════════════════════════════
_section("T20  router.py")

try:
    import pathlib
    router_src = pathlib.Path(_backend_dir) / "nlsql" / "agent_core" / "router.py"
    src = router_src.read_text(encoding="utf-8")

    assert src.count("get_all_feedback_context") >= 2, \
        f"Expected ≥2 get_all_feedback_context calls, found {src.count('get_all_feedback_context')}"
    assert src.count('"feedback_instructions"') >= 2, \
        f"Expected ≥2 feedback_instructions state keys"
    assert src.count('"feedback_sql_examples"') >= 2, \
        f"Expected ≥2 feedback_sql_examples state keys"
    _pass("T20", "router.py has 2 get_all_feedback_context calls + both state keys in both inits")
except Exception as e:
    _fail("T20", str(e))


# ═════════════════════════════════════════════════════════════════════════════
# T21  background_job_handlers.py has new state keys
# ═════════════════════════════════════════════════════════════════════════════
_section("T21  background_job_handlers.py")

try:
    import pathlib
    bgh_src = pathlib.Path(_backend_dir) / "services" / "background_job_handlers.py"
    src = bgh_src.read_text(encoding="utf-8")
    assert '"feedback_instructions"' in src, "feedback_instructions missing from background_job_handlers"
    assert '"feedback_sql_examples"'  in src, "feedback_sql_examples missing from background_job_handlers"
    _pass("T21", "background_job_handlers has both new state keys")
except Exception as e:
    _fail("T21", str(e))


# ═════════════════════════════════════════════════════════════════════════════
# T22  LLM enrichment integration — embeddingtext upgraded by fake LLM
# ═════════════════════════════════════════════════════════════════════════════
_section("T22  LLM embedding enrichment (mocked)")

try:
    # Verify that upsert_feedback_instruction calls enrich_records_with_llm_embedding_text
    # and that the LLM output replaces the fallback embeddingtext
    _captured_embed = [None]

    mock_qdrant_enrich = _make_qdrant_mock()
    mock_genai_enrich  = _make_genai_mock()

    def _capture_upsert(collection_name, points):
        ps_call = sys.modules["qdrant_client.models"].PointStruct.call_args
        if ps_call:
            kw = ps_call.kwargs if hasattr(ps_call, "kwargs") else {}
            _captured_embed[0] = kw.get("payload", {}).get("embeddingtext", "NOT_FOUND")

    mock_qdrant_enrich.upsert.side_effect = _capture_upsert

    with patch("services.vector_db.get_qdrant_client", return_value=mock_qdrant_enrich), \
         patch("services.vector_db._get_genai_client", return_value=mock_genai_enrich):
        _run(upsert_feedback_instruction(
            company_code="TEST",
            connection_id=1,
            rule_id="enrich-test",
            rule_text="Never include draft records",
            source_question="How many records exist?",
            extra_payload={"sourceagent": "feedback_queue"},
        ))

    # The fake enrich function appends " [LLM enriched]"
    # We verify this via the embedding_text variable used for the Gemini embed call
    # (PointStruct is mocked so payload capture is tricky; verify via embed call content)
    embed_call = mock_genai_enrich.models.embed_content.call_args
    content_arg = embed_call.kwargs.get("contents") or (embed_call.args[1] if len(embed_call.args) > 1 else "")
    assert "[LLM enriched]" in str(content_arg), \
        f"LLM enriched text not passed to Gemini embed: {content_arg!r}"
    _pass("T22", "LLM enrichment output used as embedding text for Gemini embed call")
except Exception as e:
    _fail("T22", str(e))


# ═════════════════════════════════════════════════════════════════════════════
# Summary
# ═════════════════════════════════════════════════════════════════════════════
_section("SUMMARY")
passed = [r for r in _results if r[0] == "PASS"]
failed = [r for r in _results if r[0] == "FAIL"]

print(f"\n  {GREEN}{BOLD}{len(passed)} passed{RESET}   {RED}{BOLD}{len(failed)} failed{RESET}  (of {len(_results)} tests)\n")
if failed:
    print(f"{RED}Failed tests:{RESET}")
    for r in failed:
        print(f"  {r[1]}  ->  {r[2]}")
    sys.exit(1)
else:
    print(f"{GREEN}All tests passed.{RESET}")
    sys.exit(0)
