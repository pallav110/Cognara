from knowledge_base.kb_logger import KBRunLog, log_field_samples


def test_field_samples_logs_five_records_and_fill_rates(tmp_path, monkeypatch):
    monkeypatch.setattr("knowledge_base.kb_logger._BACKEND_DIR", tmp_path)
    run_log = KBRunLog(run_id="run_sample", company_code="TEST", connection_id=1, kb_log=None)
    records = [
        {
            "rule_name": f"Flow {i}",
            "description": f"Description {i}" if i < 3 else None,
            "target_table": "orders" if i < 4 else None,
            "formula_sql": None,
        }
        for i in range(5)
    ]
    run_log.field_samples(
        "rule.flow_state",
        records,
        ["rule_name", "description", "target_table", "formula_sql", "business_context"],
        name_key="rule_name",
        max_samples=5,
    )
    run_log.close()
    text = (tmp_path / "KB_run_logs_run_sample.txt").read_text(encoding="utf-8")
    assert "rule.flow_state — 5 record(s)" in text
    assert "5/5 (required)" in text
    assert "Flow 0" in text
    assert "description: Description 0" in text
    assert "formula_sql: null" in text
    assert "formula_sql" in text and "n/a" in text
    assert "(optional)" in text


def test_log_field_samples_handles_empty():
    log_field_samples(
        run_id="run_empty",
        kind="rule.glossary",
        records=[],
        fields=["description"],
        name_key="rule_name",
    )
