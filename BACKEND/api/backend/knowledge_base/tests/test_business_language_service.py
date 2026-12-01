from unittest.mock import patch

import pytest

from knowledge_base.governance.business_language_service import (
    BusinessCopyBatch,
    BusinessCopyItem,
    rewrite_business_copy_batch,
)


@pytest.mark.asyncio
async def test_business_copy_uses_batches_and_rejects_technical_output():
    calls = []

    class Structured:
        async def ainvoke(self, prompt):
            calls.append(prompt)
            start = 0 if len(calls) == 1 else 25
            count = 25 if len(calls) == 1 else 1
            return BusinessCopyBatch(items=[
                BusinessCopyItem(
                    item_id=f"item-{index}",
                    title=(
                        "orders.customer_id -> customers.id"
                        if index == 0
                        else f"Business concept {index}"
                    ),
                    summary=f"Plain business meaning {index}",
                )
                for index in range(start, start + count)
            ])

    class FlashLLM:
        def with_structured_output(self, *_args, **_kwargs):
            return Structured()

    items = [
        {
            "item_id": f"item-{index}",
            "title": f"Safe fallback {index}",
            "summary": f"Fallback meaning {index}",
        }
        for index in range(26)
    ]

    with patch(
        "knowledge_base.utils.llm_provider.get_gemini_llm",
        return_value=FlashLLM(),
    ):
        result = await rewrite_business_copy_batch(items)

    assert len(calls) == 2
    assert result["item-0"].title == "Safe fallback 0"
    assert result["item-25"].title == "Business concept 25"
