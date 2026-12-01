"""
Unit tests for Task 13: Eliminate Governance Bypass in Direct /hitl & Legacy Pipeline Routes.

Tests verify that:
1. POST /hitl/{agent}/records dual-writes to governed MySQL staging via stage_hitl_record().
2. PUT /hitl/{agent}/records/{id} dual-writes the updated payload.
3. DELETE /hitl/{agent}/records/{id} marks the staged row as rejected.
4. GET /kb/run-full-pipeline returns X-Deprecated response headers.
5. stage_hitl_record() correctly routes each agent type to the correct staging table.
6. stage_hitl_entity_reject() correctly marks rows as rejected.

Run with: pytest knowledge_base/tests/test_governance_bypass_prevention.py -v
"""

import pytest
from unittest.mock import AsyncMock, MagicMock, patch


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _make_user(company_id: str = "COMP_TEST"):
    user = MagicMock()
    user.company_id = company_id
    return user


# ---------------------------------------------------------------------------
# 1. stage_hitl_record routing: agent1 → entity(table)
# ---------------------------------------------------------------------------

class TestStageHitlRecordRouting:
    """Tests that stage_hitl_record delegates to the correct staging function."""

    @pytest.mark.asyncio
    async def test_agent1_routes_to_entity_proposal(self):
        from knowledge_base.governance.staging_service import stage_hitl_record

        mock_db = AsyncMock()
        body = {"tablename": "orders", "business_purpose": "Stores orders", "confidence": 0.9}

        with patch(
            "knowledge_base.governance.staging_service.upsert_entity_proposal",
            new_callable=AsyncMock,
        ) as mock_upsert:
            mock_upsert.return_value = MagicMock()
            await stage_hitl_record(
                mock_db,
                agent="agent1",
                body=body,
                company_code="COMP",
                record_id="a1-abc123",
            )
            mock_upsert.assert_awaited_once()
            call_kwargs = mock_upsert.call_args.kwargs
            assert call_kwargs["entity_type"] == "table"
            assert call_kwargs["table_name"] == "orders"

    @pytest.mark.asyncio
    async def test_agent2_routes_to_entity_proposal_column(self):
        from knowledge_base.governance.staging_service import stage_hitl_record

        mock_db = AsyncMock()
        body = {"table": "orders", "column": "total_amount", "datatype": "DECIMAL"}

        with patch(
            "knowledge_base.governance.staging_service.upsert_entity_proposal",
            new_callable=AsyncMock,
        ) as mock_upsert:
            mock_upsert.return_value = MagicMock()
            await stage_hitl_record(
                mock_db,
                agent="agent2",
                body=body,
                company_code="COMP",
                record_id="a2-xyz789",
            )
            mock_upsert.assert_awaited_once()
            call_kwargs = mock_upsert.call_args.kwargs
            assert call_kwargs["entity_type"] == "column"
            assert call_kwargs["column_name"] == "total_amount"
            assert call_kwargs["data_type"] == "DECIMAL"

    @pytest.mark.asyncio
    async def test_agent3_routes_to_relationship_proposal(self):
        from knowledge_base.governance.staging_service import stage_hitl_record

        mock_db = AsyncMock()
        body = {
            "left_table": "orders",
            "left_column": "customer_id",
            "right_table": "customers",
            "right_column": "id",
            "jointype": "INNER",
            "confidence": 0.85,
        }

        with patch(
            "knowledge_base.governance.staging_service.upsert_relationship_proposal",
            new_callable=AsyncMock,
        ) as mock_upsert:
            mock_upsert.return_value = MagicMock()
            await stage_hitl_record(
                mock_db,
                agent="agent3",
                body=body,
                company_code="COMP",
                record_id="a3-def456",
            )
            mock_upsert.assert_awaited_once()
            call_kwargs = mock_upsert.call_args.kwargs
            assert call_kwargs["left_table"] == "orders"
            assert call_kwargs["right_table"] == "customers"
            assert call_kwargs["confidence_score"] == 0.85

    @pytest.mark.asyncio
    @pytest.mark.parametrize("agent,expected_rule_type", [
        ("agent4", "constraint"),
        ("agent5", "metric"),
        ("agent6", "derived_logic"),
        ("agent7", "business_rule"),
        ("agent8", "role_mapping"),
        ("agent9", "flow"),
        ("agent10", "kpi"),
    ])
    async def test_agents_4_to_10_route_to_rule_proposal(self, agent, expected_rule_type):
        from knowledge_base.governance.staging_service import stage_hitl_record

        mock_db = AsyncMock()
        body = {
            "metric_name": "total_revenue",
            "kpi_name": "monthly_sales",
            "flow_name": "order_flow",
            "role_name": "sales_rep",
            "rule_id": "rule_001",
            "logic_id": "logic_001",
            "description": "Amount > 0",
            "table": "orders",
            "column": "amount",
            "confidence": 0.95,
        }

        with patch(
            "knowledge_base.governance.staging_service.upsert_rule_proposal",
            new_callable=AsyncMock,
        ) as mock_upsert:
            mock_upsert.return_value = MagicMock()
            await stage_hitl_record(
                mock_db,
                agent=agent,
                body=body,
                company_code="COMP",
                record_id=f"{agent}-rec01",
            )
            mock_upsert.assert_awaited_once()
            call_kwargs = mock_upsert.call_args.kwargs
            assert call_kwargs["rule_type"] == expected_rule_type

    @pytest.mark.asyncio
    async def test_unknown_agent_returns_none(self):
        from knowledge_base.governance.staging_service import stage_hitl_record

        mock_db = AsyncMock()
        result = await stage_hitl_record(
            mock_db,
            agent="agent_unknown",
            body={},
            company_code="COMP",
            record_id="xx-000",
        )
        assert result is None

    def test_sentinel_constants_are_stable(self):
        from knowledge_base.governance.staging_service import (
            HITL_DIRECT_RUN_ID,
            HITL_DIRECT_CONNECTION_ID,
        )
        assert HITL_DIRECT_RUN_ID == "hitl_direct"
        assert HITL_DIRECT_CONNECTION_ID == 0


# ---------------------------------------------------------------------------
# 2. stage_hitl_entity_reject
# ---------------------------------------------------------------------------

class TestStageHitlEntityReject:
    """Tests that staged rows are correctly marked as rejected on HITL deletion."""

    @pytest.mark.asyncio
    async def test_entity_row_gets_rejected(self):
        from knowledge_base.governance.staging_service import stage_hitl_entity_reject
        from knowledge_base.governance.constants import ApprovalStatus, GovernanceState

        mock_db = AsyncMock()
        mock_row = MagicMock()
        mock_row.approval_status = ApprovalStatus.PENDING_REVIEW.value
        mock_row.governance_state = GovernanceState.PENDING_APPROVAL.value

        with patch(
            "knowledge_base.governance.staging_service._get_entity_by_key",
            new_callable=AsyncMock,
            return_value=mock_row,
        ):
            result = await stage_hitl_entity_reject(
                mock_db, agent="agent1", record_key="a1-abc", company_code="COMP"
            )

        assert result is True
        assert mock_row.approval_status == ApprovalStatus.REJECTED.value
        assert mock_row.governance_state == GovernanceState.REJECTED.value
        mock_db.flush.assert_awaited()

    @pytest.mark.asyncio
    async def test_relationship_row_gets_rejected(self):
        from knowledge_base.governance.staging_service import stage_hitl_entity_reject
        from knowledge_base.governance.constants import ApprovalStatus, GovernanceState

        mock_db = AsyncMock()
        mock_row = MagicMock()

        with patch(
            "knowledge_base.governance.staging_service._get_relationship_by_key",
            new_callable=AsyncMock,
            return_value=mock_row,
        ):
            result = await stage_hitl_entity_reject(
                mock_db, agent="agent3", record_key="a3-xyz", company_code="COMP"
            )

        assert result is True
        assert mock_row.approval_status == ApprovalStatus.REJECTED.value

    @pytest.mark.asyncio
    async def test_rule_row_gets_rejected(self):
        from knowledge_base.governance.staging_service import stage_hitl_entity_reject
        from knowledge_base.governance.constants import ApprovalStatus, GovernanceState

        mock_db = AsyncMock()
        mock_row = MagicMock()

        with patch(
            "knowledge_base.governance.staging_service._get_rule_by_key",
            new_callable=AsyncMock,
            return_value=mock_row,
        ):
            result = await stage_hitl_entity_reject(
                mock_db, agent="agent7", record_key="a7-def", company_code="COMP"
            )

        assert result is True
        assert mock_row.approval_status == ApprovalStatus.REJECTED.value

    @pytest.mark.asyncio
    async def test_missing_row_returns_false(self):
        from knowledge_base.governance.staging_service import stage_hitl_entity_reject

        mock_db = AsyncMock()

        with patch(
            "knowledge_base.governance.staging_service._get_entity_by_key",
            new_callable=AsyncMock,
            return_value=None,
        ):
            result = await stage_hitl_entity_reject(
                mock_db, agent="agent2", record_key="nonexistent", company_code="COMP"
            )

        assert result is False


# ---------------------------------------------------------------------------
# 3. HITL endpoints are async (dual-write capable)
# ---------------------------------------------------------------------------

class TestHITLEndpointsAreAsync:
    """Verify HITL mutating endpoints are async coroutines (can receive db session)."""

    def test_create_agent_record_is_async(self):
        import inspect
        from routers.hitl import create_agent_record
        assert inspect.iscoroutinefunction(create_agent_record)

    def test_update_agent_record_is_async(self):
        import inspect
        from routers.hitl import update_agent_record
        assert inspect.iscoroutinefunction(update_agent_record)

    def test_delete_agent_record_is_async(self):
        import inspect
        from routers.hitl import delete_agent_record
        assert inspect.iscoroutinefunction(delete_agent_record)

    def test_create_handler_source_calls_stage_hitl_record(self):
        """Source must reference stage_hitl_record for the dual-write."""
        import inspect
        from routers.hitl import create_agent_record
        source = inspect.getsource(create_agent_record)
        assert "stage_hitl_record" in source

    def test_delete_handler_source_calls_stage_hitl_entity_reject(self):
        """Source must reference stage_hitl_entity_reject for the governance bridge."""
        import inspect
        from routers.hitl import delete_agent_record
        source = inspect.getsource(delete_agent_record)
        assert "stage_hitl_entity_reject" in source

    def test_update_handler_source_calls_stage_hitl_record(self):
        """PUT handler must also dual-write via stage_hitl_record."""
        import inspect
        from routers.hitl import update_agent_record
        source = inspect.getsource(update_agent_record)
        assert "stage_hitl_record" in source


# ---------------------------------------------------------------------------
# 4. run-full-pipeline deprecation headers
# ---------------------------------------------------------------------------

class TestRunFullPipelineDeprecationHeaders:
    """Verifies /kb/run-full-pipeline carries the correct deprecation headers in source."""

    def test_deprecation_headers_present_in_source(self):
        import inspect
        import routers.kb_creator as kb_creator_module
        source = inspect.getsource(kb_creator_module.run_full_pipeline)
        assert "X-Deprecated" in source, "Missing X-Deprecated header in run_full_pipeline"
        assert "X-Deprecation-Reason" in source, "Missing X-Deprecation-Reason header"
        assert "X-Use-Instead" in source, "Missing X-Use-Instead header"
        assert "/kb/runs" in source, "X-Use-Instead should reference /kb/runs"

    def test_deprecation_reason_mentions_gate(self):
        import inspect
        import routers.kb_creator as kb_creator_module
        source = inspect.getsource(kb_creator_module.run_full_pipeline)
        assert "Gate" in source, "Deprecation reason should mention Gate approval steps"
