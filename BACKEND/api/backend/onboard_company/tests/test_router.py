"""Tests for the onboarding router (Phase 4 exit criterion).

Router functions are called directly (no HTTP layer) with service.* stubbed, matching
the mock-based async test style used elsewhere in onboard_company/tests/. Verifies:
process() returns a task_id, and status polling reflects a stubbed handler's
processing -> complete transition.
"""
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

from onboard_company import router as router_module
from onboard_company.constants import JobStatus

_ADMIN_USER = SimpleNamespace(company_id="acme_co")


@pytest.mark.asyncio
async def test_process_onboarding_returns_task_id():
    with patch.object(
        router_module.service,
        "enqueue_ingestion",
        new=AsyncMock(return_value={"task_id": "job-123", "status": JobStatus.PROCESSING.value}),
    ) as mock_enqueue:
        response = await router_module.process_onboarding(
            url="https://acme.com",
            selected_urls=None,
            connection_id=None,
            files=[],
            current_user=_ADMIN_USER,
            db=AsyncMock(),
        )

    assert response.task_id == "job-123"
    assert response.status == JobStatus.PROCESSING.value
    mock_enqueue.assert_called_once()
    _db, company_code, connection_id, urls, files = mock_enqueue.call_args[0]
    assert company_code == "acme_co"
    assert urls == ["https://acme.com"]


@pytest.mark.asyncio
async def test_process_onboarding_rejects_empty_request():
    with pytest.raises(Exception) as exc_info:
        await router_module.process_onboarding(
            url=None,
            selected_urls=None,
            connection_id=None,
            files=[],
            current_user=_ADMIN_USER,
            db=AsyncMock(),
        )
    assert getattr(exc_info.value, "status_code", None) == 400


@pytest.mark.asyncio
async def test_status_transitions_processing_to_complete_against_stubbed_handler():
    """Simulates a background handler that has just finished: get_status() first
    reflects "processing", then "complete" once the handler updates the row."""
    processing_result = {
        "status": JobStatus.PROCESSING.value,
        "percent": 30,
        "step": "mapping",
        "company_profile": None,
        "glossary_preview": None,
        "error": None,
    }
    complete_result = {
        "status": JobStatus.COMPLETE.value,
        "percent": 100,
        "step": "complete",
        "company_profile": "Acme sells widgets.",
        "glossary_preview": [{"term": "MRR", "definition": "Monthly recurring revenue."}],
        "error": None,
    }

    with patch.object(
        router_module.service, "get_status", new=AsyncMock(side_effect=[processing_result, complete_result])
    ):
        first = await router_module.get_onboarding_status(
            task_id="job-123", current_user=_ADMIN_USER, db=AsyncMock()
        )
        second = await router_module.get_onboarding_status(
            task_id="job-123", current_user=_ADMIN_USER, db=AsyncMock()
        )

    assert first.status == JobStatus.PROCESSING.value
    assert second.status == JobStatus.COMPLETE.value
    assert second.company_profile == "Acme sells widgets."
    assert second.glossary_preview[0]["term"] == "MRR"


@pytest.mark.asyncio
async def test_status_missing_job_returns_404():
    with patch.object(router_module.service, "get_status", new=AsyncMock(return_value=None)):
        with pytest.raises(Exception) as exc_info:
            await router_module.get_onboarding_status(
                task_id="unknown", current_user=_ADMIN_USER, db=AsyncMock()
            )
    assert getattr(exc_info.value, "status_code", None) == 404
