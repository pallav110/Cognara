from evaluations.run_stream_evaluation import (
    _artifact_from_message,
    _collect,
    _first_sql,
    fetch_session_artifact,
    join_conditions_from_artifact,
)


def test_first_sql_prefers_generated_sql_then_sql_query_then_sql():
    assert _first_sql({"sql_query": "SELECT 1", "sql": "SELECT 2"}) == "SELECT 1"
    assert _first_sql({"sql": "SELECT 2"}) == "SELECT 2"
    assert _first_sql({"generated_sql": "SELECT 3", "sql_query": "SELECT 1"}) == "SELECT 3"


def test_collect_extracts_sql_from_final_answer_payload():
    result = {
        "grounded_tables": [],
        "ranked_grounded_tables": [],
        "generated_sql": "",
        "interrupt": None,
        "error": "",
        "complete": False,
    }
    _collect(
        {
            "type": "final_answer",
            "payload": {
                "response_type": "chart",
                "sql_query": "SELECT COUNT(*) FROM customers",
            },
        },
        result,
    )
    assert result["generated_sql"] == "SELECT COUNT(*) FROM customers"
    assert result["complete"] is True


def test_artifact_from_message_reads_sql_key_from_thought_process():
    artifact = _artifact_from_message(
        {
            "message_type": "assistant",
            "thought_process": {"sql": "SELECT 1", "grounded_tables": ["customers"]},
            "chart_data": None,
        }
    )
    assert artifact["generated_sql"] == "SELECT 1"


def test_artifact_from_message_reads_sql_query_from_chart_data():
    artifact = _artifact_from_message(
        {
            "message_type": "assistant",
            "thought_process": {},
            "chart_data": {"sql_query": "SELECT COUNT(*) FROM customers"},
        }
    )
    assert artifact["generated_sql"] == "SELECT COUNT(*) FROM customers"


def test_join_conditions_from_kb_used_joins():
    artifact = {
        "kb_used": {
            "joins": [
                {
                    "left_table": "oim_jobs",
                    "left_column": "status_fk",
                    "right_table": "status",
                    "right_column": "status_id",
                }
            ]
        }
    }
    jc = join_conditions_from_artifact(artifact)
    assert jc == [{
        "from_table": "oim_jobs",
        "from_col": "status_fk",
        "to_table": "status",
        "to_col": "status_id",
    }]


def test_fetch_session_artifact_reads_generated_sql_from_thought_process(monkeypatch):
    class FakeResponse:
        def raise_for_status(self):
            return None

        def json(self):
            return {
                "messages": [
                    {
                        "message_type": "assistant",
                        "thought_process": (
                            '{"generated_sql":"SELECT 1","grounded_tables":["customers"]}'
                        ),
                    }
                ]
            }

    monkeypatch.setattr(
        "evaluations.run_stream_evaluation.requests.get",
        lambda *args, **kwargs: FakeResponse(),
    )
    artifact = fetch_session_artifact("http://test", "token", 123)
    assert artifact["generated_sql"] == "SELECT 1"
    assert artifact["grounded_tables"] == ["customers"]
