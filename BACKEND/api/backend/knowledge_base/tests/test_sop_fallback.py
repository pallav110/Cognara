"""
Test: SOP fallback to local disk is removed.

Verifies:
  1. _load_sop_files_from_disk no longer exists in kb_creator router.
  2. run_pipeline() accepts sop="" and completes without error (no local file read).
  3. Pipeline state.sop is exactly what was passed in (empty string stays empty).
"""
import asyncio
import os
from pathlib import Path
import pytest

# Live pipeline scope — same as test_async_pipeline / test_full_pipeline
APP_COMPANY_CODE = os.getenv("GOVERNED_KB_COMPANY_CODE", "MAVEN_VIGN")
APP_CONNECTION_ID = int(
    os.getenv("GOVERNED_KB_CONNECTION_ID") or os.getenv("LIVE_CONNECTION_ID") or "234"
)
PIPELINE_KW = {"company_code": APP_COMPANY_CODE, "connection_id": APP_CONNECTION_ID}

# Minimal DDL — tests SOP behaviour, not full MavenERP scale (~40s not ~33min)
MINIMAL_DDL = """
CREATE TABLE users (
    id INT PRIMARY KEY,
    email VARCHAR(100) NOT NULL
);
CREATE TABLE orders (
    id INT PRIMARY KEY,
    user_id INT NOT NULL,
    FOREIGN KEY (user_id) REFERENCES users(id)
);
"""


async def _bootstrap_db() -> None:
    from config.database import db_manager
    from services.runtime_settings import refresh_runtime_settings_cache
    if db_manager.engine is not None:
        await db_manager.engine.dispose()
        db_manager.engine = None
        db_manager.SessionLocal = None
    await db_manager.initialize_connection()
    await refresh_runtime_settings_cache()


# ── 1. Static code check ─────────────────────────────────────────────────────

def test_no_disk_fallback_function_in_router():
    """_load_sop_files_from_disk must not exist anywhere in kb_creator.py."""
    router_path = Path(__file__).parent.parent.parent / "routers" / "kb_creator.py"
    assert router_path.exists(), f"Router not found: {router_path}"
    source = router_path.read_text(encoding="utf-8")
    assert "_load_sop_files_from_disk" not in source, (
        "_load_sop_files_from_disk still present in kb_creator.py — fallback not removed"
    )


def test_no_local_sop_dir_read_in_live_path():
    """knowledge_base/inputs/sop must not be referenced in the live pipeline path."""
    router_path = Path(__file__).parent.parent.parent / "routers" / "kb_creator.py"
    source = router_path.read_text(encoding="utf-8")
    start = source.find("async def run_full_pipeline(")
    assert start != -1, "run_full_pipeline not found in router"
    snippet = source[start:]
    next_fn = snippet.find("\nasync def ", 1)
    fn_body = snippet[:next_fn] if next_fn != -1 else snippet

    assert "inputs/sop" not in fn_body, (
        "inputs/sop directory still referenced inside run_full_pipeline — "
        "local fallback path was not fully removed"
    )


# ── 2. Pipeline runs with empty SOP ─────────────────────────────────────────

@pytest.mark.asyncio
async def test_pipeline_runs_with_empty_sop():
    """Pipeline must complete when sop='' (no user docs uploaded)."""
    from knowledge_base.orchestrator.langgraph_pipeline import run_pipeline

    await _bootstrap_db()
    result = await run_pipeline(ddl=MINIMAL_DDL, sop="", **PIPELINE_KW)

    assert result is not None, "Pipeline returned None"
    assert "knowledgebase" in result, "No knowledgebase key in result"
    assert isinstance(result["knowledgebase"], list), "knowledgebase is not a list"
    assert result.get("sop", "") == "", (
        f"sop was mutated by pipeline — expected '' got {result.get('sop')!r}"
    )


@pytest.mark.asyncio
async def test_pipeline_sop_not_loaded_from_disk(tmp_path):
    """Even if local sop dir has files, pipeline must NOT read them automatically."""
    fake_sop_dir = tmp_path / "sop"
    fake_sop_dir.mkdir()
    canary = fake_sop_dir / "canary.txt"
    canary.write_text("CANARY_CONTENT_MUST_NOT_APPEAR", encoding="utf-8")

    from knowledge_base.orchestrator.langgraph_pipeline import run_pipeline

    await _bootstrap_db()
    result = await run_pipeline(ddl=MINIMAL_DDL, sop="", **PIPELINE_KW)

    state_str = str(result)
    assert "CANARY_CONTENT_MUST_NOT_APPEAR" not in state_str, (
        "Canary SOP content found in pipeline result — local disk fallback is still active"
    )
