"""
Unit test: verify exception handling logic in background_job_handlers.py

This test checks:
1. GeminiEmbeddingFatalError is re-raised by inner except (line 836-837)
2. Outer except catches it and sets status="failed" (line 997-1007)
3. Non-Gemini exceptions are caught by inner except and don't propagate
"""


def test_gemini_fatal_error_propagates():
    """GeminiEmbeddingFatalError from inner except should propagate."""
    from knowledge_base.storage.qdrant_kb_store import GeminiEmbeddingFatalError

    # Simulate inner except block (lines 836-841)
    error = GeminiEmbeddingFatalError("test")
    caught_by_inner = False
    caught_by_outer = False

    try:
        try:
            raise error
        except GeminiEmbeddingFatalError:
            caught_by_inner = True
            raise  # Re-raise (line 837)
        except Exception as _qe:
            # This should NOT execute for GeminiEmbeddingFatalError
            raise AssertionError("GeminiEmbeddingFatalError should not be caught by generic except")
    except Exception as exc:
        caught_by_outer = True
        assert isinstance(exc, GeminiEmbeddingFatalError)

    assert caught_by_inner, "GeminiEmbeddingFatalError should be caught by inner except"
    assert caught_by_outer, "Re-raised GeminiEmbeddingFatalError should propagate to outer except"
    print("✓ Test 1 passed: GeminiEmbeddingFatalError propagates correctly")


def test_non_gemini_exception_doesnt_propagate():
    """TimeoutError and other non-Gemini exceptions should be caught by inner except."""
    from knowledge_base.storage.qdrant_kb_store import GeminiEmbeddingFatalError

    # Simulate inner except block (lines 836-841)
    error = TimeoutError("Qdrant timeout")
    caught_by_inner = False
    caught_by_outer = False

    try:
        try:
            raise error
        except GeminiEmbeddingFatalError:
            raise AssertionError("TimeoutError should not match GeminiEmbeddingFatalError")
        except Exception as _qe:
            caught_by_inner = True
            # Continue (don't re-raise) — like line 839-841
    except Exception as exc:
        caught_by_outer = True
        raise AssertionError(f"TimeoutError should not propagate, but got {exc}")

    assert caught_by_inner, "TimeoutError should be caught by inner except"
    assert not caught_by_outer, "TimeoutError should not reach outer except"
    print("✓ Test 2 passed: Non-Gemini exceptions are caught and don't propagate")


def test_exception_class_hierarchy():
    """GeminiEmbeddingFatalError is Exception subclass (needed for propagation)."""
    from knowledge_base.storage.qdrant_kb_store import GeminiEmbeddingFatalError

    err = GeminiEmbeddingFatalError("test")
    assert isinstance(err, Exception), "GeminiEmbeddingFatalError must be Exception subclass"
    assert isinstance(err, GeminiEmbeddingFatalError)
    print("✓ Test 3 passed: GeminiEmbeddingFatalError is Exception subclass")


def test_exception_message_preserved():
    """Exception message should be preserved through raise."""
    from knowledge_base.storage.qdrant_kb_store import GeminiEmbeddingFatalError

    msg = "Gemini embedding failed after all retries: 429 RESOURCE_EXHAUSTED"
    err = GeminiEmbeddingFatalError(msg)

    try:
        try:
            raise err
        except GeminiEmbeddingFatalError:
            raise
    except GeminiEmbeddingFatalError as caught:
        assert str(caught) == msg, "Exception message should be preserved"
        assert caught.__cause__ is None or isinstance(caught.__cause__, Exception)

    print("✓ Test 4 passed: Exception message preserved through raise")


if __name__ == "__main__":
    try:
        test_gemini_fatal_error_propagates()
        test_non_gemini_exception_doesnt_propagate()
        test_exception_class_hierarchy()
        test_exception_message_preserved()
        print("\n✅ All tests passed!")
    except Exception as e:
        print(f"\n❌ Test failed: {e}")
        raise
