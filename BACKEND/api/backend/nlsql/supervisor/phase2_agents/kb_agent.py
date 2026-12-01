import asyncio
import logging
from typing_extensions import TypedDict
from langgraph.graph import StateGraph, START, END
from nlsql.agent_core.kb_adapter import KBAdapter

_log = logging.getLogger("nlsql.supervisor.phase2_agents.kb_agent")


class KBAgentState(TypedDict, total=False):
    grounded_tables: list
    company_code: str
    connection_id: str
    structured_intent: dict
    gap_fill_instructions: str
    investigation_plan: dict
    kb_agent_result: dict


def _to_dict_list(items) -> list:
    result = []
    for i in (items or []):
        if hasattr(i, "model_dump"):
            result.append(i.model_dump())
        elif isinstance(i, dict):
            result.append(i)
        elif hasattr(i, "__dict__"):
            d = {k: v for k, v in i.__dict__.items() if not k.startswith("_")}
            result.append(d)
        else:
            result.append({"value": str(i)})
    return result


async def kb_agent_node(state: KBAgentState) -> dict:
    tables = state.get("grounded_tables") or []
    company_code = state.get("company_code", "")
    connection_id = state.get("connection_id", "")
    intent = state.get("structured_intent") or {}
    metric = intent.get("metric") or ""
    entities = " ".join(intent.get("key_entities") or [])
    dims = " ".join(intent.get("dimensions") or [])
    # #9: fold replan gap-fill instructions + #6: planner retrieval targets into
    # the semantic search query so a replan actually fetches the missing context
    # instead of repeating the identical retrieval.
    gap_fill = state.get("gap_fill_instructions", "") or ""
    plan = state.get("investigation_plan") or {}
    retrieval_targets = " ".join(plan.get("retrieval_targets") or [])
    query = f"{metric} {entities} {dims} {retrieval_targets} {gap_fill}".strip()

    if not company_code:
        return {"kb_agent_result": {"joins": [], "metrics": [], "constraints": [], "business_rules": [], "mandatory_filters": [], "kpis": []}}

    adapter = KBAdapter()

    async def _safe(coro):
        try:
            return await coro
        except Exception as e:
            _log.warning("[kb_agent] lookup error: %s", e)
            return []

    joins, metrics, constraints, biz_rules, mand_filters, kpis = await asyncio.gather(
        _safe(adapter.get_joins(tables=tables, company_code=company_code, connection_id=connection_id)),
        _safe(adapter.get_metrics(query=query, company_code=company_code, connection_id=connection_id, tables=tables, top_k=8)),
        _safe(adapter.get_constraints(query=query, tables=tables, company_code=company_code, connection_id=connection_id, top_k=8)),
        _safe(adapter.get_business_rules(query=query, company_code=company_code, connection_id=connection_id, top_k=5)),
        _safe(adapter.get_mandatory_filters(tables=tables, company_code=company_code, connection_id=connection_id)),
        _safe(adapter.get_kpis(query=query, company_code=company_code, connection_id=connection_id, top_k=5)),
    )

    result = {
        "joins": _to_dict_list(joins),
        "metrics": _to_dict_list(metrics),
        "constraints": _to_dict_list(constraints),
        "business_rules": _to_dict_list(biz_rules),
        "mandatory_filters": _to_dict_list(mand_filters),
        "kpis": _to_dict_list(kpis),
    }

    _log.info("[kb_agent] joins=%d metrics=%d biz_rules=%d filters=%d",
              len(result["joins"]), len(result["metrics"]),
              len(result["business_rules"]), len(result["mandatory_filters"]))
    return {"kb_agent_result": result}


def build_kb_agent():
    builder = StateGraph(KBAgentState)
    builder.add_node("kb_agent", kb_agent_node)
    builder.add_edge(START, "kb_agent")
    builder.add_edge("kb_agent", END)
    return builder.compile()
