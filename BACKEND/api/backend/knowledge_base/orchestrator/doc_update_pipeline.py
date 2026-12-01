"""
Doc Update Pipeline (doc_update mode)

Graph topology:
  agent0 → doc_scope_check → doc_relationships_node
         → [needs_graph_rebuild=True]  graph_builder_temp → agents_gate
         → [needs_graph_rebuild=False] agents_gate
         → [agent4-9 parallel] → agent10 → agent12 → graph_persist_final → kb_persist_final → END

No agents 1/2/3, no table_recs, no schema deletes.
graph_builder_temp (sets graph_temp) is conditional — only when new FK joins were extracted.
graph_persist_final always runs after agent12 so relationships_validated is populated before
build_final_graph fetches from Qdrant and merges the new validated joins into state["graph"].
"""
from __future__ import annotations

import logging

logger = logging.getLogger(__name__)


def build_doc_update_pipeline():
    """Build and compile the doc_update LangGraph pipeline."""
    from langgraph.graph import StateGraph, END

    from knowledge_base.orchestrator.langgraph_pipeline import (
        PipelineState,
        _timed_node,
        _wrap_sequential_agent,
        _wrap_triggered_agent,
        _wrap_always_agent,
        _dispatch_semantic_agents,
        _route_after_agent0,
        _graph_persist_final,
        _kb_persist_final,
    )
    from knowledge_base.agents.agent0_capability import agent0_capability_detector
    from knowledge_base.agents.agent4_constraints import agent4_constraints
    from knowledge_base.agents.agent5_metrics import agent5_metrics
    from knowledge_base.agents.agent6_derived_logic import agent6_derived_logic
    from knowledge_base.agents.agent7_business_rules import agent7_business_rules
    from knowledge_base.agents.agent8_role_mapping import agent8_role_mapping
    from knowledge_base.agents.agent9_flows import agent9_flows
    from knowledge_base.agents.agent10_kpis import agent10_kpis
    from knowledge_base.agents.agent12_validation import agent12_validation
    from knowledge_base.graph.build_graph import build_temp_graph
    from knowledge_base.orchestrator.doc_scope import doc_scope_check
    from knowledge_base.orchestrator.doc_relationships import (
        doc_relationships_node,
        _route_after_doc_relationships,
        _agents_gate_node,
    )

    agent4_w = _wrap_triggered_agent(agent4_constraints,    "constraints",   "constraints",   "Agent4")
    agent5_w = _wrap_triggered_agent(agent5_metrics,        "metrics",       "metrics",       "Agent5")
    agent6_w = _wrap_triggered_agent(agent6_derived_logic,  "derived_logic", "derivedlogic",  "Agent6")
    agent7_w = _wrap_triggered_agent(agent7_business_rules, "business_rules","businessrules", "Agent7")
    agent8_w = _wrap_always_agent(agent8_role_mapping, "rolemappings", "Agent8")
    agent9_w = _wrap_always_agent(agent9_flows,        "flows",        "Agent9")

    sg = StateGraph(PipelineState)

    sg.add_node("agent0",             _timed_node(_wrap_sequential_agent(agent0_capability_detector, "Agent0"),    "agent0"))
    sg.add_node("doc_scope_check",    _timed_node(_wrap_sequential_agent(doc_scope_check,            "DocScope"),  "doc_scope_check"))
    sg.add_node("doc_relationships",  _timed_node(_wrap_sequential_agent(doc_relationships_node,     "DocRels"),   "doc_relationships"))
    sg.add_node("graph_builder_temp", _timed_node(_wrap_sequential_agent(build_temp_graph,           "GraphTemp"), "graph_builder_temp"))
    sg.add_node("graph_persist_final",_timed_node(_wrap_sequential_agent(_graph_persist_final,       "GraphFinal"),"graph_persist_final"))
    sg.add_node("agents_gate",        _timed_node(_wrap_sequential_agent(_agents_gate_node,          "AgentsGate"),"agents_gate"))
    sg.add_node("agent4",  _timed_node(agent4_w, "agent4"))
    sg.add_node("agent5",  _timed_node(agent5_w, "agent5"))
    sg.add_node("agent6",  _timed_node(agent6_w, "agent6"))
    sg.add_node("agent7",  _timed_node(agent7_w, "agent7"))
    sg.add_node("agent8",  _timed_node(agent8_w, "agent8"))
    sg.add_node("agent9",  _timed_node(agent9_w, "agent9"))
    sg.add_node("agent10",            _timed_node(_wrap_sequential_agent(agent10_kpis, "Agent10", own_accumulator_keys=("kpis",)), "agent10"))
    sg.add_node("agent12",            _timed_node(_wrap_sequential_agent(agent12_validation, "Agent12"), "agent12"))
    sg.add_node("kb_persist_final",   _timed_node(_wrap_sequential_agent(_kb_persist_final,  "KBFinal"), "kb_persist_final"))

    sg.set_entry_point("agent0")
    sg.add_conditional_edges("agent0", _route_after_agent0, {"halt": END, "continue": "doc_scope_check"})
    sg.add_edge("doc_scope_check",   "doc_relationships")

    # Conditional: new joins found → rebuild graph, else skip to agents_gate
    sg.add_conditional_edges(
        "doc_relationships",
        _route_after_doc_relationships,
        {
            "graph_builder_temp": "graph_builder_temp",
            "agents_gate":        "agents_gate",
        },
    )

    # Graph rebuild path → converge at agents_gate (graph_persist_final deferred to after agent12)
    sg.add_edge("graph_builder_temp", "agents_gate")

    # Fan-out from convergence point.
    # Do NOT pass a path_map list — Send objects are self-describing.
    # Adding a path_map alongside Send causes LangGraph to apply two routing
    # passes, doubling operator.add accumulation for every parallel result.
    sg.add_conditional_edges(
        "agents_gate",
        _dispatch_semantic_agents,
    )

    for a in ["agent4", "agent5", "agent6", "agent7", "agent8", "agent9"]:
        sg.add_edge(a, "agent10")

    sg.add_edge("agent10",             "agent12")
    sg.add_edge("agent12",             "graph_persist_final")
    sg.add_edge("graph_persist_final", "kb_persist_final")
    sg.add_edge("kb_persist_final",    END)

    return sg.compile()
