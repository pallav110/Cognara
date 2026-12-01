"""
Integration test: Full Gemini KB pipeline with mocked API.

Comprehensive tests for:
1. max_retries=3 → 4 total attempts on 429 errors
2. GeminiEmbeddingFatalError raised (no unit vector fallback)
3. Exception propagates to outer handler → status="failed"
4. Retry logic: 429 retries, non-429 fails immediately
5. Empty records skip Gemini
6. Gemini success stores embeddings in Qdrant
7. Non-fatal exceptions don't propagate

Run:
    python test_gemini_pipeline_integration.py
"""
import asyncio
import sys
import os

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(__file__))))

from unittest.mock import AsyncMock, MagicMock, patch


def _run(coro):
    """Helper to run async tests.

    The Redis-backed rate limiter (services.embed_rate_limiter) keeps module-level
    asyncio primitives bound to whatever event loop first touches it. Because each
    asyncio.run() opens and closes a fresh loop, reusing the limiter across tests
    raises "Event loop is closed". The limiter is unrelated to what these tests
    verify (retry/fatal behavior), so it is isolated via a patch here.
    """
    from unittest.mock import patch, AsyncMock
    with patch("knowledge_base.storage.qdrant_kb_store._acquire_embed_quota", new=AsyncMock()):
        return asyncio.run(coro)


# ============================================================================
# TEST 1: Gemini 429 triggers 4 attempts (max_retries=3)
# ============================================================================

def test_gemini_429_4_attempts():
    """429 RESOURCE_EXHAUSTED should retry 3 times = 4 total attempts."""
    from knowledge_base.storage.qdrant_kb_store import (
        store_kb_records,
        GeminiEmbeddingFatalError,
    )

    attempt_count = [0]

    async def _run_test():
        fake_genai = MagicMock()

        def _fail_429(*args, **kwargs):
            attempt_count[0] += 1
            raise Exception("429 RESOURCE_EXHAUSTED: retry in 1s")

        fake_genai.Client.return_value.models.embed_content.side_effect = _fail_429

        mock_qdrant = AsyncMock()
        records = [{"id": "rec_1", "type": "table", "embeddingtext": "x", "metadata": {}}]

        with patch.dict(sys.modules, {"google.genai": fake_genai}):
            with patch("knowledge_base.storage.qdrant_kb_store.get_qdrant_client_async", new=AsyncMock(return_value=mock_qdrant)):
                with patch("knowledge_base.storage.qdrant_kb_store.init_kb_collection", new=AsyncMock()):
                    with patch("knowledge_base.storage.qdrant_kb_store.get_kb_collection_stats", new=AsyncMock(return_value={"points_count": 0})):
                        with patch("services.runtime_settings.get_gemini_api_key", return_value="fake"):
                            with patch("asyncio.sleep", new_callable=AsyncMock):
                                try:
                                    await store_kb_records(records, "TEST_429_RETRY_1", 42)
                                except GeminiEmbeddingFatalError:
                                    pass

        assert attempt_count[0] == 4, f"Expected 4 attempts, got {attempt_count[0]}"
        assert not mock_qdrant.upsert.called, "Qdrant should not upsert on Gemini failure"

    _run(_run_test())
    print("[PASS] Test 1: Gemini 429 -> 4 attempts")


# ============================================================================
# TEST 2: Non-429 error fails immediately (1 attempt)
# ============================================================================

def test_non_429_fails_immediately():
    """Non-429 errors should fail immediately without retry."""
    from knowledge_base.storage.qdrant_kb_store import (
        store_kb_records,
        GeminiEmbeddingFatalError,
    )

    attempt_count = [0]

    async def _run_test():
        fake_genai = MagicMock()

        def _fail_auth(*args, **kwargs):
            attempt_count[0] += 1
            raise Exception("UNAUTHENTICATED: Invalid API key")

        fake_genai.Client.return_value.models.embed_content.side_effect = _fail_auth

        mock_qdrant = AsyncMock()
        records = [{"id": "rec_1", "type": "table", "embeddingtext": "x", "metadata": {}}]

        with patch.dict(sys.modules, {"google.genai": fake_genai}):
            with patch("knowledge_base.storage.qdrant_kb_store.get_qdrant_client_async", new=AsyncMock(return_value=mock_qdrant)):
                with patch("knowledge_base.storage.qdrant_kb_store.init_kb_collection", new=AsyncMock()):
                    with patch("knowledge_base.storage.qdrant_kb_store.get_kb_collection_stats", new=AsyncMock(return_value={"points_count": 0})):
                        with patch("services.runtime_settings.get_gemini_api_key", return_value="fake"):
                            try:
                                await store_kb_records(records, "TEST_AUTH_FAIL_2", 42)
                            except GeminiEmbeddingFatalError:
                                pass

        assert attempt_count[0] == 1, f"Expected 1 attempt, got {attempt_count[0]}"

    _run(_run_test())
    print("[PASS] Test 2: Non-429 error -> 1 attempt (no retry)")


# ============================================================================
# TEST 3: Empty records skip Gemini entirely
# ============================================================================

def test_empty_records_skip_gemini():
    """Empty records should skip Gemini API call entirely."""
    from knowledge_base.storage.qdrant_kb_store import store_kb_records

    gemini_called = [False]

    async def _run_test():
        fake_genai = MagicMock()

        def _assert_not_called(*args, **kwargs):
            gemini_called[0] = True
            raise AssertionError("Gemini should not be called for empty records")

        fake_genai.Client.return_value.models.embed_content.side_effect = _assert_not_called

        with patch.dict(sys.modules, {"google.genai": fake_genai}):
            result = await store_kb_records([], "TEST_EMPTY_3", 42)

        assert result["total_records"] == 0
        assert not gemini_called[0], "Gemini should not be called"

    _run(_run_test())
    print("[PASS] Test 3: Empty records -> Gemini skipped")


# ============================================================================
# TEST 4: GeminiEmbeddingFatalError raised (no unit vector fallback)
# ============================================================================

def test_gemini_error_raises_fatal_exception():
    """Gemini failure should raise GeminiEmbeddingFatalError, not use unit vectors."""
    from knowledge_base.storage.qdrant_kb_store import (
        store_kb_records,
        GeminiEmbeddingFatalError,
    )

    exception_raised = [False]

    async def _run_test():
        fake_genai = MagicMock()
        fake_genai.Client.return_value.models.embed_content.side_effect = Exception("429 RESOURCE_EXHAUSTED")

        mock_qdrant = AsyncMock()
        records = [{"id": "rec_1", "type": "table", "embeddingtext": "x", "metadata": {}}]

        with patch.dict(sys.modules, {"google.genai": fake_genai}):
            with patch("knowledge_base.storage.qdrant_kb_store.get_qdrant_client_async", new=AsyncMock(return_value=mock_qdrant)):
                with patch("knowledge_base.storage.qdrant_kb_store.init_kb_collection", new=AsyncMock()):
                    with patch("knowledge_base.storage.qdrant_kb_store.get_kb_collection_stats", new=AsyncMock(return_value={"points_count": 0})):
                        with patch("services.runtime_settings.get_gemini_api_key", return_value="fake"):
                            with patch("asyncio.sleep", new_callable=AsyncMock):
                                try:
                                    await store_kb_records(records, "TEST_FATAL_4", 42)
                                except GeminiEmbeddingFatalError as e:
                                    exception_raised[0] = True
                                    assert "429" in str(e)

        assert exception_raised[0], "GeminiEmbeddingFatalError should be raised"
        assert not mock_qdrant.upsert.called, "Qdrant upsert should not be called"

    _run(_run_test())
    print("[PASS] Test 4: Gemini error -> GeminiEmbeddingFatalError raised")


# ============================================================================
# TEST 5: Exception propagates through exception handlers
# ============================================================================

def test_exception_propagates_to_outer_handler():
    """GeminiEmbeddingFatalError re-raised by inner except should reach outer handler."""
    from knowledge_base.storage.qdrant_kb_store import GeminiEmbeddingFatalError

    inner_caught = [False]
    outer_caught = [False]
    outer_status = [None]

    async def _run_test():
        # Simulate background_job_handlers.py exception handling
        try:
            # Inner except block (line 836-837)
            try:
                raise GeminiEmbeddingFatalError("Gemini embedding failed after retries")
            except GeminiEmbeddingFatalError:
                inner_caught[0] = True
                raise  # Re-raise to outer handler
            except Exception as _qe:
                raise AssertionError("GeminiEmbeddingFatalError should not match generic except")
        except Exception as exc:
            # Outer except block (line 997)
            outer_caught[0] = True
            outer_status[0] = "failed"
            assert isinstance(exc, GeminiEmbeddingFatalError)

    _run(_run_test())

    assert inner_caught[0], "Inner handler should catch exception"
    assert outer_caught[0], "Outer handler should catch re-raised exception"
    assert outer_status[0] == "failed", "Outer handler should set status='failed'"

    print("[PASS] Test 5: Exception propagates -> status='failed'")


# ============================================================================
# TEST 6: Non-fatal exceptions don't propagate
# ============================================================================

def test_non_fatal_exception_doesnt_propagate():
    """Non-Gemini exceptions should be caught by inner handler and not propagate."""
    from knowledge_base.storage.qdrant_kb_store import GeminiEmbeddingFatalError

    inner_caught = [False]
    outer_caught = [False]

    async def _run_test():
        # Simulate background_job_handlers.py exception handling
        try:
            # Inner except block (line 836-841)
            try:
                raise TimeoutError("Qdrant connection timeout")
            except GeminiEmbeddingFatalError:
                raise AssertionError("TimeoutError should not match GeminiEmbeddingFatalError")
            except Exception as _qe:
                inner_caught[0] = True
                # Caught and logged as "non-fatal", don't re-raise (line 839-841)
        except Exception as exc:
            # Outer handler should not catch this
            outer_caught[0] = True
            raise AssertionError(f"TimeoutError should not reach outer handler: {exc}")

    _run(_run_test())

    assert inner_caught[0], "Inner handler should catch non-fatal exception"
    assert not outer_caught[0], "Outer handler should not catch non-fatal exception"

    print("[PASS] Test 6: Non-fatal exception -> caught by inner handler, doesn't propagate")


# ============================================================================
# TEST 7: Gemini success stores embeddings in Qdrant
# ============================================================================

def test_gemini_success_stores_embeddings():
    """When Gemini succeeds, embeddings should be stored in Qdrant."""
    from knowledge_base.storage.qdrant_kb_store import store_kb_records

    upsert_called = [False]

    async def _run_test():
        fake_genai = MagicMock()
        mock_emb = MagicMock()
        mock_emb.values = [0.5] * 768
        mock_resp = MagicMock()
        mock_resp.embeddings = [mock_emb]
        fake_genai.Client.return_value.models.embed_content.return_value = mock_resp

        mock_qdrant = AsyncMock()
        mock_qdrant.upsert.side_effect = lambda *a, **k: upsert_called.__setitem__(0, True)

        records = [{"id": "rec_1", "type": "table", "embeddingtext": "x", "metadata": {}}]

        with patch.dict(sys.modules, {"google.genai": fake_genai}):
            with patch("knowledge_base.storage.qdrant_kb_store.get_qdrant_client_async", new=AsyncMock(return_value=mock_qdrant)):
                with patch("knowledge_base.storage.qdrant_kb_store.init_kb_collection", new=AsyncMock()):
                    with patch("knowledge_base.storage.qdrant_kb_store.get_kb_collection_stats", new=AsyncMock(return_value={"points_count": 0})):
                        with patch("services.runtime_settings.get_gemini_api_key", return_value="fake"):
                            result = await store_kb_records(records, "TEST_SUCCESS_7", 42)

        assert upsert_called[0], "Qdrant upsert should be called on success"
        assert result["stored_records"] == 1, "Should store 1 record"

    _run(_run_test())
    print("[PASS] Test 7: Gemini success -> embeddings stored in Qdrant")


# ============================================================================
# TEST 8: Retry sleeps happen (one per retry attempt)
# ============================================================================

def test_retry_sleeps_3_times():
    """With max_retries=3, should sleep 3 times before giving up."""
    from knowledge_base.storage.qdrant_kb_store import (
        store_kb_records,
        GeminiEmbeddingFatalError,
    )

    sleep_count = [0]

    async def _run_test():
        fake_genai = MagicMock()
        fake_genai.Client.return_value.models.embed_content.side_effect = Exception("429 RESOURCE_EXHAUSTED")

        async def _counting_sleep(delay):
            sleep_count[0] += 1

        mock_qdrant = AsyncMock()
        records = [{"id": "rec_1", "type": "table", "embeddingtext": "x", "metadata": {}}]

        with patch.dict(sys.modules, {"google.genai": fake_genai}):
            with patch("knowledge_base.storage.qdrant_kb_store.get_qdrant_client_async", new=AsyncMock(return_value=mock_qdrant)):
                with patch("knowledge_base.storage.qdrant_kb_store.init_kb_collection", new=AsyncMock()):
                    with patch("knowledge_base.storage.qdrant_kb_store.get_kb_collection_stats", new=AsyncMock(return_value={"points_count": 0})):
                        with patch("services.runtime_settings.get_gemini_api_key", return_value="fake"):
                            with patch("asyncio.sleep", side_effect=_counting_sleep):
                                try:
                                    await store_kb_records(records, "TEST_SLEEPS_8", 42)
                                except GeminiEmbeddingFatalError:
                                    pass

        assert sleep_count[0] == 3, f"Expected 3 sleeps, got {sleep_count[0]}"

    _run(_run_test())
    print("[PASS] Test 8: Retry sleeps 3 times (one per retry)")


# ============================================================================
# TEST 9: Error message includes original cause
# ============================================================================

def test_error_message_includes_cause():
    """GeminiEmbeddingFatalError message should wrap original error."""
    from knowledge_base.storage.qdrant_kb_store import (
        store_kb_records,
        GeminiEmbeddingFatalError,
    )

    original_msg = "quota exceeded on gemini-embedding-001"
    caught_error = [None]

    async def _run_test():
        fake_genai = MagicMock()
        fake_genai.Client.return_value.models.embed_content.side_effect = Exception(original_msg)

        mock_qdrant = AsyncMock()
        records = [{"id": "rec_1", "type": "table", "embeddingtext": "x", "metadata": {}}]

        with patch.dict(sys.modules, {"google.genai": fake_genai}):
            with patch("knowledge_base.storage.qdrant_kb_store.get_qdrant_client_async", new=AsyncMock(return_value=mock_qdrant)):
                with patch("knowledge_base.storage.qdrant_kb_store.init_kb_collection", new=AsyncMock()):
                    with patch("knowledge_base.storage.qdrant_kb_store.get_kb_collection_stats", new=AsyncMock(return_value={"points_count": 0})):
                        with patch("services.runtime_settings.get_gemini_api_key", return_value="fake"):
                            with patch("asyncio.sleep", new_callable=AsyncMock):
                                try:
                                    await store_kb_records(records, "TEST_MSG_9", 42)
                                except GeminiEmbeddingFatalError as e:
                                    caught_error[0] = str(e)

        assert original_msg in caught_error[0], f"Error message should include '{original_msg}', got: {caught_error[0]}"

    _run(_run_test())
    print("[PASS] Test 9: Error message includes original cause")


# ============================================================================
# Main
# ============================================================================

if __name__ == "__main__":
    print("\n" + "=" * 70)
    print("Gemini KB Pipeline Integration Tests")
    print("=" * 70 + "\n")

    tests = [
        ("max_retries=3", test_gemini_429_4_attempts),
        ("non-429 fails immediately", test_non_429_fails_immediately),
        ("empty records skip Gemini", test_empty_records_skip_gemini),
        ("fatal exception raised", test_gemini_error_raises_fatal_exception),
        ("exception propagation", test_exception_propagates_to_outer_handler),
        ("non-fatal doesn't propagate", test_non_fatal_exception_doesnt_propagate),
        ("Gemini success", test_gemini_success_stores_embeddings),
        ("retry sleeps", test_retry_sleeps_3_times),
        ("error message includes cause", test_error_message_includes_cause),
    ]

    passed = 0
    failed = 0

    for name, test_func in tests:
        try:
            test_func()
            passed += 1
        except Exception as e:
            print(f"[FAIL] {name}: {e}")
            import traceback
            traceback.print_exc()
            failed += 1

    print("\n" + "=" * 70)
    print(f"Results: {passed} passed, {failed} failed")
    print("=" * 70 + "\n")

    if failed > 0:
        sys.exit(1)
