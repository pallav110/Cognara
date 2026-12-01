import asyncio
from datetime import datetime
import time

import pytest

from knowledge_base.governance.schema_catalog import SchemaCatalog
from knowledge_base.governance.technical_understanding import (
    REQUIRED_OUTPUTS,
    build_relationship_evidence,
    collect_relationship_evidence,
    build_stage2_outputs,
    profile_catalog,
)


class FakeExecutor:
    def __init__(self):
        self.sql = []

    async def execute_query_async(self, sql):
        self.sql.append(sql)
        if "COUNT" in sql.upper():
            return [{"__row_count": 2}]
        return [
            {"id": 1, "email": "a@example.test", "created_at": datetime(2026, 1, 1)},
            {"id": 2, "email": None, "created_at": datetime(2026, 1, 2)},
        ]


def _catalog():
    return SchemaCatalog.from_snapshot({
        "dialect": "mysql",
        "tables": {
            "customers": {
                "comment": "Customer master records",
                "columns": [
                    {"name": "id", "type": "BIGINT", "is_primary_key": True, "nullable": False},
                    {"name": "email", "type": "VARCHAR(255)", "comment": "Contact email"},
                    {"name": "created_at", "type": "TIMESTAMP"},
                ],
            }
        },
    })


def _relationship_catalog():
    return SchemaCatalog.from_snapshot({
        "dialect": "mysql",
        "tables": {
            "orders": {"columns": [
                {"name": "id", "type": "BIGINT", "is_primary_key": True},
                {"name": "customer_id", "type": "BIGINT"},
                {"name": "email", "type": "VARCHAR(255)"},
            ]},
            "customers": {"columns": [
                {"name": "id", "type": "BIGINT", "is_primary_key": True},
                {"name": "account_id", "type": "BIGINT"},
            ]},
        },
    })


def _candidate(left_column="customer_id", right_column="id"):
    return {
        "left_table": "orders",
        "left_column": left_column,
        "right_table": "customers",
        "right_column": right_column,
    }


@pytest.mark.asyncio
async def test_profiles_are_bounded_numeric_evidence_without_raw_values():
    executor = FakeExecutor()
    profiles = await profile_catalog(executor, _catalog(), sample_limit=25)

    profile = profiles["customers"]
    assert profile["status"] == "complete"
    assert profile["sample_limit"] == 25
    assert profile["row_count"] == 2
    assert profile["columns"]["email"] == {
        "status": "blocked",
        "reason": "sensitive_column_not_sampled",
    }
    sample_sql = next(sql for sql in executor.sql if "COUNT" not in sql.upper())
    assert "email" not in sample_sql.lower()
    assert profile["columns"]["created_at"]["date_max"] == "2026-01-02T00:00:00"
    assert "a@example.test" not in str(profile)


@pytest.mark.asyncio
async def test_manifest_contains_all_outputs_and_business_summary():
    catalog = _catalog()
    profiles = await profile_catalog(FakeExecutor(), catalog)

    outputs = build_stage2_outputs(
        catalog,
        schema_fingerprint="abc123",
        table_profiles=profiles,
        relationship_count=0,
        verified_at="2026-08-27T00:00:00+00:00",
    )

    assert outputs["complete"] is True
    assert set(outputs["counts"]) == set(REQUIRED_OUTPUTS)
    assert outputs["tables"]["customers"]["entity_identity_proposal"]["candidate_grain"] == ["id"]
    assert outputs["tables"]["customers"]["columns"]["id"]["catalog_column"] == {
        "data_type": "BIGINT",
        "type_family": "integer",
        "nullable": False,
        "default": None,
        "is_primary_key": True,
        "is_unique": False,
    }
    classification = outputs["tables"]["customers"]["columns"]["email"]["classification_proposal"]
    assert classification["classification"] == "sensitive"
    assert classification["status"] == "proposed"
    assert outputs["discovery_summary"]["message"] == (
        "Discovered 1 tables and 3 columns; proposed 0 relationship candidates."
    )
    assert outputs["source_comments"][0]["evidence_id"].startswith("src_comment_")
    assert outputs["source_comments"][0]["location"] == {
        "table": "customers", "column": None
    }
    assert outputs["source_comments"][0]["verified_at"] == "2026-08-27T00:00:00+00:00"


def test_partial_profiles_are_valid_evidence_but_reported_as_partial():
    outputs = build_stage2_outputs(
        _catalog(),
        schema_fingerprint="abc123",
        table_profiles={"customers": {"status": "partial"}},
        relationship_count=0,
    )

    assert outputs["complete"] is True
    assert outputs["missing_outputs"] == []
    assert outputs["discovery_summary"]["profile_coverage"] == {
        "complete": 0,
        "partial": 1,
        "skipped": 0,
        "blocked": 0,
    }


def test_missing_profile_record_stops_stage2_readiness():
    outputs = build_stage2_outputs(
        _catalog(), schema_fingerprint="abc123", table_profiles={}, relationship_count=0
    )
    assert outputs["complete"] is False
    assert outputs["missing_outputs"] == ["ProfileEvidence"]


def test_all_blocked_profiles_stop_stage2_readiness():
    outputs = build_stage2_outputs(
        _catalog(),
        schema_fingerprint="abc123",
        table_profiles={
            "customers": {
                "status": "unavailable",
                "reason": "source_executor_unavailable",
            }
        },
        relationship_count=0,
    )

    assert outputs["complete"] is False
    assert outputs["missing_outputs"] == ["ProfileEvidence"]
    assert outputs["blocking_reason"] == "stage2_profiling_unavailable"
    assert outputs["discovery_summary"]["profile_coverage"] == {
        "complete": 0,
        "partial": 0,
        "skipped": 0,
        "blocked": 1,
    }


def test_mongo_skipped_profiles_are_valid_stage2_evidence():
    """Mongo intentionally skips SQL probes; catalog-only profiles must not block."""
    outputs = build_stage2_outputs(
        _catalog(),
        schema_fingerprint="abc123",
        table_profiles={
            "customers": {
                "status": "skipped",
                "reason": "mongodb_sql_probes_skipped",
                "columns": {},
            }
        },
        relationship_count=0,
    )

    assert outputs["complete"] is True
    assert outputs["missing_outputs"] == []
    assert outputs["blocking_reason"] is None
    assert outputs["discovery_summary"]["profile_coverage"] == {
        "complete": 0,
        "partial": 0,
        "skipped": 1,
        "blocked": 0,
    }


@pytest.mark.asyncio
async def test_completed_profile_checkpoint_is_reused_without_source_query():
    executor = FakeExecutor()
    existing = {"customers": {"status": "partial", "columns": {}, "row_count": None}}
    profiles = await profile_catalog(executor, _catalog(), existing_profiles=existing)
    assert profiles == existing
    assert executor.sql == []


@pytest.mark.asyncio
async def test_idle_disconnect_is_checkpointed_and_later_tables_continue():
    catalog = SchemaCatalog.from_snapshot({
        "dialect": "mysql",
        "tables": {
            "customers": {"columns": [{"name": "id", "type": "BIGINT"}]},
            "orders": {"columns": [{"name": "id", "type": "BIGINT"}]},
            "payments": {"columns": [{"name": "id", "type": "BIGINT"}]},
        },
    })

    class ReconnectingExecutor:
        def __init__(self):
            self.sql = []
            self.disconnected = False

        async def execute_query_async(self, sql):
            self.sql.append(sql)
            if "orders" in sql and "COUNT" in sql.upper() and not self.disconnected:
                self.disconnected = True
                raise RuntimeError("Lost connection to source database during query")
            if "COUNT" in sql.upper():
                return [{"__row_count": 1}]
            return [{"id": 1}]

    executor = ReconnectingExecutor()
    checkpoints = []

    async def checkpoint(table_name, profile):
        checkpoints.append((table_name, profile["status"]))

    profiles = await profile_catalog(
        executor,
        catalog,
        concurrency=1,
        existing_profiles={"customers": {"status": "complete", "row_count": 10, "columns": {}}},
        checkpoint_callback=checkpoint,
    )

    assert not any("customers" in sql for sql in executor.sql)
    assert profiles["orders"]["status"] == "partial"
    assert profiles["payments"]["status"] == "complete"
    assert checkpoints == [("orders", "partial"), ("payments", "complete")]


@pytest.mark.asyncio
async def test_relationship_evidence_reports_bounded_progress_for_partial_rows():
    catalog = SchemaCatalog.from_snapshot({
        "dialect": "mysql",
        "tables": {
            "orders": {"columns": [{"name": "customer_id", "type": "BIGINT"}]},
            "customers": {"columns": [{"name": "id", "type": "BIGINT"}]},
        },
    })
    candidates = [
        {
            "left_table": "orders",
            "left_column": "customer_id",
            "right_table": "customers",
            "right_column": "id",
        }
        for _ in range(10)
    ]
    updates = []

    async def progress(completed, total, _evidence):
        updates.append((completed, total))

    class UnavailableExecutor:
        async def execute_query_async(self, _sql):
            raise RuntimeError("source unavailable")

    evidence = await collect_relationship_evidence(
        UnavailableExecutor(),
        catalog,
        {},
        candidates,
        progress_callback=progress,
    )

    # No source executor produces partial evidence, but progress is still a
    # truthful completion counter rather than a success counter.
    assert len(evidence) == 10
    assert updates[-1] == (10, 10)
    assert updates == sorted(updates)


@pytest.mark.asyncio
async def test_profile_catalog_skips_sampling_for_empty_tables():
    class EmptyTableExecutor:
        def __init__(self):
            self.sql = []

        async def execute_query_async(self, sql):
            self.sql.append(sql)
            if "COUNT" in sql.upper():
                return [{"__row_count": 0}]
            return []

    executor = EmptyTableExecutor()
    profiles = await profile_catalog(executor, _catalog(), sample_limit=25)

    assert profiles["customers"]["row_count"] == 0
    assert profiles["customers"]["sample_count"] == 0
    assert profiles["customers"]["sample_skipped"] == "empty_table"
    assert all("SELECT" not in sql.upper() or "COUNT" in sql.upper() for sql in executor.sql)


def test_relationship_structural_fast_path_marks_fk_key_backed_complete():
    catalog = SchemaCatalog.from_snapshot({
        "dialect": "mysql",
        "tables": {
            "orders": {"columns": [
                {"name": "id", "type": "BIGINT", "is_primary_key": True},
                {"name": "customer_id", "type": "BIGINT"},
            ]},
            "customers": {"columns": [
                {"name": "id", "type": "BIGINT", "is_primary_key": True},
            ]},
        },
    })
    evidence = build_relationship_evidence(catalog, {}, [{
        "left_table": "orders",
        "left_column": "customer_id",
        "right_table": "customers",
        "right_column": "id",
        "edge_type": "FK",
        "origin": "ddl",
    }])

    assert evidence[0]["evidence_status"] == "complete"
    assert evidence[0]["evidence_source"] == "structural_fast_path"
    assert evidence[0]["referential_match_percent"] is None


def test_relationship_candidates_have_structural_and_profile_evidence():
    catalog = _catalog()
    profiles = {
        "customers": {"columns": {"id": {"null_ratio": 0.0, "distinct_ratio": 1.0}}}
    }
    evidence = build_relationship_evidence(catalog, profiles, [{
        "left_table": "customers",
        "left_column": "id",
        "right_table": "customers",
        "right_column": "id",
    }])
    assert evidence[0]["endpoint_exists"] is True
    assert evidence[0]["type_compatible"] is True
    assert evidence[0]["key_backed"] is True
    assert evidence[0]["left_null_ratio"] == 0.0


@pytest.mark.asyncio
async def test_relationship_evidence_adds_bounded_referential_and_fanout_results():
    catalog = _catalog()
    evidence = await collect_relationship_evidence(
        FakeExecutor(), catalog, {}, [{
            "left_table": "customers",
            "left_column": "id",
            "right_table": "customers",
            "right_column": "id",
        }], sample_limit=25,
    )
    assert evidence[0]["referential_match_percent"] == 100.0
    assert evidence[0]["fanout_impact"] == 1.0
    assert evidence[0]["evidence_status"] == "complete"
    assert evidence[0]["sample_limit"] == 25


@pytest.mark.asyncio
async def test_relationship_sampling_is_bounded_concurrent_and_deduplicated():
    class ConcurrentExecutor:
        def __init__(self):
            self.active = 0
            self.max_active = 0
            self.calls = []

        async def execute_query_async(self, sql):
            self.calls.append(sql)
            self.active += 1
            self.max_active = max(self.max_active, self.active)
            await asyncio.sleep(0.02)
            self.active -= 1
            return [{"id": 1, "customer_id": 1}]

    executor = ConcurrentExecutor()
    candidates = [_candidate(), _candidate(), _candidate("id", "account_id")]
    evidence = await collect_relationship_evidence(
        executor,
        _relationship_catalog(),
        {},
        candidates,
        concurrency=2,
    )

    assert executor.max_active == 2
    assert len(executor.calls) == 4  # four unique (table, column) samples
    assert [item["left_column"] for item in evidence] == ["customer_id", "customer_id", "id"]
    assert all(item["evidence_status"] == "complete" for item in evidence)


@pytest.mark.asyncio
async def test_relationship_sampling_skips_sensitive_columns_without_querying_them():
    executor = FakeExecutor()
    evidence = await collect_relationship_evidence(
        executor,
        _relationship_catalog(),
        {},
        [_candidate("email", "id")],
        concurrency=2,
    )

    assert all("email" not in sql.lower() for sql in executor.sql)
    assert evidence[0]["evidence_status"] == "partial"
    assert evidence[0]["evidence_reason"] == "sensitive_column_not_sampled"


@pytest.mark.asyncio
async def test_relationship_query_timeout_is_partial_and_does_not_block_other_evidence():
    class TimeoutExecutor:
        async def execute_query_async(self, sql):
            if "customer_id" in sql:
                await asyncio.sleep(0.05)
            return [{"id": 1, "customer_id": 1, "account_id": 1}]

    evidence = await collect_relationship_evidence(
        TimeoutExecutor(),
        _relationship_catalog(),
        {},
        [_candidate(), _candidate("id", "account_id")],
        concurrency=2,
        timeout_seconds=0.01,
    )

    assert evidence[0]["evidence_status"] == "partial"
    assert evidence[0]["evidence_reason"] == "query_timeout"
    assert evidence[1]["evidence_status"] == "complete"


@pytest.mark.asyncio
async def test_relationship_overall_budget_returns_partial_evidence_promptly():
    class SlowExecutor:
        async def execute_query_async(self, _sql):
            await asyncio.sleep(1)
            return []

    started = time.monotonic()
    evidence = await collect_relationship_evidence(
        SlowExecutor(),
        _relationship_catalog(),
        {},
        [_candidate()],
        concurrency=2,
        timeout_seconds=1,
        overall_timeout_seconds=0.02,
    )

    assert time.monotonic() - started < 0.5
    assert evidence[0]["evidence_status"] == "partial"
    assert evidence[0]["evidence_reason"] == "overall_budget_exhausted"


@pytest.mark.asyncio
async def test_relationship_checkpoint_resume_reuses_completed_evidence():
    executor = FakeExecutor()
    existing = [{
        **_candidate(),
        "evidence_status": "complete",
        "referential_match_percent": 99.0,
        "fanout_impact": 1.0,
    }]
    checkpoints = []

    async def checkpoint(completed, total, evidence):
        checkpoints.append((completed, total, len(evidence)))

    result = await collect_relationship_evidence(
        executor,
        _relationship_catalog(),
        {},
        [_candidate()],
        existing_evidence=existing,
        progress_callback=checkpoint,
    )

    assert executor.sql == []
    assert result[0]["referential_match_percent"] == 99.0
    assert checkpoints == [(1, 1, 1)]


@pytest.mark.asyncio
async def test_relationship_sampling_logs_start_progress_and_completion(caplog):
    executor = FakeExecutor()
    with caplog.at_level("INFO"):
        await collect_relationship_evidence(
            executor,
            _relationship_catalog(),
            {},
            [_candidate()],
            concurrency=2,
        )

    messages = [record.getMessage() for record in caplog.records]
    assert any("relationship evidence sampling start" in message for message in messages)
    assert any("relationship column sampling progress" in message for message in messages)
    assert any("relationship evidence sampling complete" in message for message in messages)
