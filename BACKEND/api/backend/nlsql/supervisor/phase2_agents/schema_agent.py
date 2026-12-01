import asyncio
import logging
from typing_extensions import TypedDict
from langgraph.graph import StateGraph, START, END
from nlsql.agent_core.kb_adapter import KBAdapter
from services.schema_cache import get_cached_table_schema
from nlsql.agent_core.tools import get_langchain_db

_log = logging.getLogger("nlsql.supervisor.phase2_agents.schema_agent")


class SchemaAgentState(TypedDict, total=False):
    grounded_tables: list
    company_code: str
    connection_id: str
    structured_intent: dict
    gap_fill_instructions: str
    investigation_plan: dict
    schema_agent_result: dict


def _resolve_table_names(requested: list, available: list) -> list:
    """Case-insensitive resolution of requested table names against actual DB names."""
    lower_map = {t.lower(): t for t in available}
    resolved = []
    for t in requested:
        actual = lower_map.get(t.lower())
        if actual:
            resolved.append(actual)
        else:
            _log.warning("[schema_agent] table '%s' not found in DB (available: %s)", t, sorted(available))
    return resolved


async def schema_agent_node(state: SchemaAgentState) -> dict:
    tables = state.get("grounded_tables") or []
    company_code = state.get("company_code", "")
    connection_id = state.get("connection_id", "")
    intent = state.get("structured_intent") or {}

    # Build rich query from full intent for semantic search.
    # #9: include replan gap-fill + #6: planner retrieval targets so replan and
    # planning actually steer column/table discovery.
    parts = [intent.get("metric") or ""]
    parts += intent.get("key_entities") or []
    parts += intent.get("dimensions") or []
    plan = state.get("investigation_plan") or {}
    parts += plan.get("retrieval_targets") or []
    gap_fill = state.get("gap_fill_instructions", "") or ""
    if gap_fill:
        parts.append(gap_fill)
    query = " ".join(p for p in parts if p).strip()

    if not tables or not company_code:
        return {"schema_agent_result": {}}

    adapter = KBAdapter()

    # Step 1: get available DB tables + langchain_db handle
    conn_id_int = int(connection_id) if str(connection_id).isdigit() else 0
    langchain_db = get_langchain_db(conn_id_int)
    available = []
    if langchain_db is not None:
        try:
            available = langchain_db.get_usable_table_names()
            _log.info("[schema_agent] conn=%s available tables (%d): %s", conn_id_int, len(available), sorted(available))
        except Exception:
            pass
    else:
        _log.warning("[schema_agent] conn=%s langchain_db not registered — DDL unavailable", conn_id_int)

    # Step 2: resolve grounded tables (exact/case-insensitive)
    resolved_tables = _resolve_table_names(tables, available) if available else list(tables)

    # Step 3: semantic discovery via Qdrant — find tables matching the full query
    # that phase1 may have missed (e.g. query mentions "sold" but only "products" was grounded)
    if company_code and query and available:
        try:
            kb_results = await adapter.get_tables(query=query, company_code=company_code, connection_id=connection_id, top_k=10)
            lower_available = {t.lower(): t for t in available}
            for kb_t in kb_results:
                tname = (kb_t.get("table") or "").strip()
                actual = lower_available.get(tname.lower())
                if actual and actual not in resolved_tables:
                    _log.info("[schema_agent] Qdrant discovered table '%s' for query '%s'", actual, query[:80])
                    resolved_tables.append(actual)
        except Exception as e:
            _log.warning("[schema_agent] Qdrant table discovery failed: %s", e)

    # Step 4: fetch DDL for all resolved tables
    ddl_str = ""
    if langchain_db is not None and resolved_tables:
        try:
            ddl_str = await get_cached_table_schema(conn_id_int, resolved_tables[:10], langchain_db) or ""
        except Exception as e:
            _log.warning("[schema_agent] DDL fetch failed: %s", e)

    # Per-table column + derived logic (concurrent, use resolved names for KB queries)
    async def _fetch_table(table_name: str):
        try:
            cols = await adapter.get_columns_by_query(
                query=f"{query} {table_name}",
                company_code=company_code,
                connection_id=connection_id,
                top_k=20,
            )
            derived = await adapter.get_derived_logic(
                query=f"{query} {table_name}",
                tables=[table_name],
                company_code=company_code,
                connection_id=connection_id,
                top_k=5,
            )
            col_list = []
            for c in (cols or []):
                if isinstance(c, dict):
                    col_list.append(c)
                elif hasattr(c, "model_dump"):
                    col_list.append(c.model_dump())
                elif hasattr(c, "__dict__"):
                    col_list.append({k: v for k, v in c.__dict__.items() if not k.startswith("_")})
                else:
                    _log.warning("[schema_agent] unknown col type %s: %s", type(c), c)
            derived_list = []
            for d in (derived or []):
                if isinstance(d, dict):
                    derived_list.append(d.get("logic") or str(d))
                elif hasattr(d, "logic"):
                    derived_list.append(d.logic)
                elif hasattr(d, "model_dump"):
                    dm = d.model_dump()
                    derived_list.append(dm.get("logic") or str(dm))
                else:
                    derived_list.append(str(d))
            return table_name, col_list, derived_list
        except Exception as e:
            _log.warning("[schema_agent] table=%s failed: %s", table_name, e)
            return table_name, [], []

    fetched = await asyncio.gather(*[_fetch_table(t) for t in resolved_tables])

    result = {}
    for table_name, col_list, derived_list in fetched:
        result[table_name] = {
            "ddl": ddl_str,
            "columns": col_list,
            "derived_logic": derived_list,
        }

    _log.info("[schema_agent] processed %d tables", len(result))
    return {"schema_agent_result": result}


def build_schema_agent():
    builder = StateGraph(SchemaAgentState)
    builder.add_node("schema_agent", schema_agent_node)
    builder.add_edge(START, "schema_agent")
    builder.add_edge("schema_agent", END)
    return builder.compile()
