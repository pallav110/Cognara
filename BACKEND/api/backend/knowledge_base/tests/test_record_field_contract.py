from knowledge_base.governance.record_field_contract import (
    audit_records,
    field_applicability,
    missing_required_fields,
)


def test_source_description_is_optional_for_entities():
    assert field_applicability("entity.table", "source_description") == "optional"
    assert field_applicability("entity.column", "source_description") == "optional"
    assert missing_required_fields("entity.table", {
        "table_name": "orders",
        "technical_description": "Technical table orders; primary key order_id.",
        "business_description": "Orders",
        "description_source": "physical_name",
        "description_confidence": 0.25,
        "approval_status": "pending_review",
        "version": 1,
        "source_description": None,
    }) == []


def test_ai_proposal_is_optional_but_stage4_contract_is_required():
    assert field_applicability("entity.table", "ai_proposed_description") == "optional"
    missing = missing_required_fields("entity.table", {"table_name": "orders"})
    assert "technical_description" in missing
    assert "business_description" in missing
    assert "ai_proposed_description" not in missing


def test_flow_sql_fields_are_not_applicable():
    assert field_applicability("rule.flow_state", "formula_sql") == "not_applicable"
    assert field_applicability("rule.role_semantics", "aggregation") == "not_applicable"


def test_audit_records_lists_all_required_violators():
    records = [
        {"rule_name": "ok", "description": "d", "target_table": "orders"},
        {"rule_name": "missing_desc", "description": None, "target_table": "orders"},
        {"rule_name": None, "description": "d", "target_table": "orders"},
    ]
    audit = audit_records("rule.flow_state", records, name_key="rule_name")
    assert audit["total"] == 3
    assert audit["failed"] == 2
    missing = {tuple(v["missing"]) for v in audit["violators"]}
    assert ("description",) in missing
    assert ("rule_name",) in missing


def test_unwrap_snapshot_tables_ignores_wrapper_keys():
    from knowledge_base.orchestrator.segments import _unwrap_snapshot_tables

    wrapper, names = _unwrap_snapshot_tables({
        "dialect": "mysql",
        "tables": {"orders": {}, "customers": {}},
    })
    assert wrapper == ["dialect", "tables"]
    assert names == ["customers", "orders"]


def test_log_vector_drain_complete_appends_after_close(tmp_path, monkeypatch):
    monkeypatch.setattr("knowledge_base.kb_logger._BACKEND_DIR", tmp_path)
    from knowledge_base.kb_logger import KBRunLog, close_kb_run_log, get_kb_run_log
    from knowledge_base.governance.vector_outbox_worker import log_vector_drain_complete

    run_id = "run_drain"
    log = get_kb_run_log(run_id=run_id, company_code="TEST", connection_id=1)
    log.ok("segment c done")
    close_kb_run_log(run_id)

    log_vector_drain_complete(run_id, {
        "by_run": {run_id: {"claimed": 4, "completed": 4, "failed": 0, "retried": 0}},
    })
    text = (tmp_path / f"KB_run_logs_{run_id}.txt").read_text(encoding="utf-8")
    assert "VECTOR UPSERT COMPLETE" in text
    assert "Successfully upserted to Qdrant" in text
    assert text.count("KB PIPELINE RUN LOG") == 1
