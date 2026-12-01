"""
Tests for Gemini embedding failure handling in store_kb_records.

Task 1: max_retries reduced from 5 → 3 (4 total attempts on persistent 429).
Task 2: store_kb_records raises GeminiEmbeddingFatalError — no unit-vector fallback.
        The exception propagates to run_kb_pipeline_job's generic except Exception
        handler which already writes status="failed" to DB and publishes an error SSE.

Run from api/backend/:
    python -m pytest knowledge_base/tests/test_gemini_embedding_failure.py -v
"""
import asyncio
import sys
import pytest
from unittest.mock import AsyncMock, MagicMock, patch

from knowledge_base.storage import qdrant_kb_store
from knowledge_base.storage.qdrant_kb_store import (
    GeminiEmbeddingFatalError,
    get_gemini_embeddings,
    store_kb_records,
)

TEST_COMPANY_CODE = "TEST001"
TEST_CONNECTION_ID = 999


def _run(coro):
    # The Redis-backed rate limiter (services.embed_rate_limiter) keeps module-level
    # asyncio primitives bound to the first event loop that touches it. Because each
    # asyncio.run() opens and closes a fresh loop, reusing the limiter across tests
    # raises "Event loop is closed". Isolate the limiter (unrelated to the retry/fatal
    # behavior under test) so the tests can each run in their own loop.
    from unittest.mock import AsyncMock, patch
    with patch("knowledge_base.storage.qdrant_kb_store._acquire_embed_quota", new=AsyncMock()):
        return asyncio.run(coro)


# ── Fixtures ──────────────────────────────────────────────────────────────────

# NOTE: The previous in-module sliding-window rate limiter (_embed_window /
# _rate_limit_lock) has been removed from production; the rate limiter now lives
# in services/embed_rate_limiter.py (Redis-backed, cross-process). Because the
# mock-asyncio.sleep tests keep each case well under the 2700 texts/min window,
# no fixture-based reset is required.

@pytest.fixture
def fake_genai():
    """
    Inject a stub google.genai into sys.modules so retry tests run without
    real credentials or network. The stub's Client().models.embed_content
    is a plain MagicMock — individual tests set its side_effect.
    """
    fake_module = MagicMock()
    fake_types = MagicMock()
    fake_module.Client.return_value.models.embed_content = MagicMock()

    patches = {
        "google.genai": fake_module,
        "google.genai.types": fake_types,
    }
    with patch.dict(sys.modules, patches):
        # Also satisfy "from google import genai" by monkey-patching the google package.
        import google
        _orig = getattr(google, "genai", None)
        google.genai = fake_module
        try:
            yield fake_module
        finally:
            if _orig is not None:
                google.genai = _orig
            else:
                try:
                    del google.genai
                except AttributeError:
                    pass


@pytest.fixture
def sample_records():
    return [
        {
            "id": f"rec_{i}",
            "type": "table",
            "embeddingtext": f"embedding text for record {i}",
            "metadata": {"tables": [f"tbl_{i}"], "tags": [], "columns": []},
        }
        for i in range(3)
    ]


# ── Task 1: retry count ───────────────────────────────────────────────────────

class TestRetryCount:
    """max_retries=3 → 4 total attempts (0,1,2 retry; 3 raises)."""

    def test_makes_4_total_attempts_on_persistent_429(self, fake_genai):
        """embed_content is called exactly 4 times before the exception propagates."""
        call_count = [0]

        def _always_fail(*args, **kwargs):
            call_count[0] += 1
            raise Exception("429 RESOURCE_EXHAUSTED: retry in 1s")

        fake_genai.Client.return_value.models.embed_content.side_effect = _always_fail

        async def _run_test():
            with patch("asyncio.sleep", new_callable=AsyncMock):
                with patch("services.runtime_settings.get_gemini_api_key", return_value="fake-key"):
                    with pytest.raises(Exception, match="429"):
                        await get_gemini_embeddings(["hello"])

        _run(_run_test())
        assert call_count[0] == 4, (
            f"Expected 4 total calls (max_retries=3 → attempts 0..3), got {call_count[0]}"
        )

    def test_sleeps_exactly_3_times_before_fatal_raise(self, fake_genai):
        """Exactly 3 retry backoff sleeps happen — one per retry attempt."""
        # _acquire_embed_quota may also call asyncio.sleep when quota is full,
        # but with an empty window (cleared by fixture) and only 1 text it never sleeps.
        sleep_calls = [0]

        def _always_fail(*args, **kwargs):
            raise Exception("429 RESOURCE_EXHAUSTED: retry in 1s")

        async def _counting_sleep(delay):
            sleep_calls[0] += 1

        fake_genai.Client.return_value.models.embed_content.side_effect = _always_fail

        async def _run_test():
            with patch("asyncio.sleep", side_effect=_counting_sleep):
                with patch("services.runtime_settings.get_gemini_api_key", return_value="fake-key"):
                    with pytest.raises(Exception):
                        await get_gemini_embeddings(["hello"])

        _run(_run_test())
        assert sleep_calls[0] == 3, (
            f"Expected 3 retry sleeps (max_retries=3), got {sleep_calls[0]}"
        )

    def test_succeeds_on_4th_attempt_within_retry_budget(self, fake_genai):
        """A batch that fails 3 times then succeeds completes without raising."""
        call_count = [0]

        def _fail_then_succeed(*args, **kwargs):
            call_count[0] += 1
            if call_count[0] < 4:
                raise Exception("429 RESOURCE_EXHAUSTED: retry in 1s")
            mock_emb = MagicMock()
            mock_emb.values = [0.5] * 768
            mock_resp = MagicMock()
            mock_resp.embeddings = [mock_emb]
            return mock_resp

        fake_genai.Client.return_value.models.embed_content.side_effect = _fail_then_succeed

        async def _run_test():
            with patch("asyncio.sleep", new_callable=AsyncMock):
                with patch("services.runtime_settings.get_gemini_api_key", return_value="fake-key"):
                    return await get_gemini_embeddings(["hello"])

        result = _run(_run_test())
        assert len(result) == 1
        assert len(result[0]) == 768
        assert call_count[0] == 4

    def test_non_429_error_raises_immediately_without_retry(self, fake_genai):
        """A non-rate-limit error (e.g. auth failure) does not trigger retry backoff."""
        call_count = [0]

        def _auth_fail(*args, **kwargs):
            call_count[0] += 1
            raise Exception("UNAUTHENTICATED: API key invalid")

        fake_genai.Client.return_value.models.embed_content.side_effect = _auth_fail

        async def _run_test():
            with patch("asyncio.sleep", new_callable=AsyncMock) as mock_sleep:
                with patch("services.runtime_settings.get_gemini_api_key", return_value="fake-key"):
                    with pytest.raises(Exception, match="UNAUTHENTICATED"):
                        await get_gemini_embeddings(["hello"])
                assert mock_sleep.call_count == 0, "Non-429 errors must not retry"

        _run(_run_test())
        assert call_count[0] == 1


# ── Task 2: GeminiEmbeddingFatalError raised, no unit-vector fallback ─────────

class TestStoreKbRecordsNoFallback:
    """store_kb_records must raise GeminiEmbeddingFatalError — never fall back to unit vectors."""

    def _qdrant_patches(self, mock_qdrant):
        return [
            patch("knowledge_base.storage.qdrant_kb_store.init_kb_collection", new=AsyncMock()),
            patch(
                "knowledge_base.storage.qdrant_kb_store.get_qdrant_client_async",
                new=AsyncMock(return_value=mock_qdrant),
            ),
            patch(
                "knowledge_base.storage.qdrant_kb_store.get_kb_collection_stats",
                new=AsyncMock(return_value={"points_count": 0, "status": "green"}),
            ),
        ]

    def test_raises_gemini_fatal_error_on_embedding_failure(self, sample_records):
        """GeminiEmbeddingFatalError is raised — not silently swallowed."""
        mock_qdrant = AsyncMock()

        async def _run_test():
            with patch(
                "knowledge_base.storage.qdrant_kb_store.get_gemini_embeddings",
                new=AsyncMock(side_effect=Exception("RESOURCE_EXHAUSTED")),
            ):
                for p in self._qdrant_patches(mock_qdrant):
                    p.start()
                try:
                    await store_kb_records(sample_records, TEST_COMPANY_CODE, TEST_CONNECTION_ID)
                finally:
                    for p in self._qdrant_patches(mock_qdrant):
                        p.stop()

        with pytest.raises(GeminiEmbeddingFatalError):
            _run(_run_test())

    def test_qdrant_upsert_not_called_when_gemini_fails(self, sample_records):
        """Qdrant upsert must never be called when Gemini embedding raises."""
        mock_qdrant = AsyncMock()

        async def _run_test():
            with patch(
                "knowledge_base.storage.qdrant_kb_store.get_gemini_embeddings",
                new=AsyncMock(side_effect=Exception("RESOURCE_EXHAUSTED")),
            ):
                with patch("knowledge_base.storage.qdrant_kb_store.init_kb_collection", new=AsyncMock()):
                    with patch(
                        "knowledge_base.storage.qdrant_kb_store.get_qdrant_client_async",
                        new=AsyncMock(return_value=mock_qdrant),
                    ):
                        with patch(
                            "knowledge_base.storage.qdrant_kb_store.get_kb_collection_stats",
                            new=AsyncMock(return_value={"points_count": 0, "status": "green"}),
                        ):
                            try:
                                await store_kb_records(sample_records, TEST_COMPANY_CODE, TEST_CONNECTION_ID)
                            except GeminiEmbeddingFatalError:
                                pass

        _run(_run_test())
        mock_qdrant.upsert.assert_not_called()

    def test_error_message_wraps_original_cause(self, sample_records):
        """GeminiEmbeddingFatalError.args[0] must contain the original error string."""
        cause = "quota exceeded on gemini-embedding-001"
        mock_qdrant = AsyncMock()

        async def _run_test():
            with patch(
                "knowledge_base.storage.qdrant_kb_store.get_gemini_embeddings",
                new=AsyncMock(side_effect=Exception(cause)),
            ):
                with patch("knowledge_base.storage.qdrant_kb_store.init_kb_collection", new=AsyncMock()):
                    with patch(
                        "knowledge_base.storage.qdrant_kb_store.get_qdrant_client_async",
                        new=AsyncMock(return_value=mock_qdrant),
                    ):
                        with patch(
                            "knowledge_base.storage.qdrant_kb_store.get_kb_collection_stats",
                            new=AsyncMock(return_value={"points_count": 0, "status": "green"}),
                        ):
                            await store_kb_records(sample_records, TEST_COMPANY_CODE, TEST_CONNECTION_ID)

        with pytest.raises(GeminiEmbeddingFatalError, match=cause):
            _run(_run_test())

    def test_empty_records_returns_early_without_calling_gemini(self):
        """Empty record list returns immediately — Gemini is never invoked."""
        async def _run_test():
            with patch(
                "knowledge_base.storage.qdrant_kb_store.get_gemini_embeddings",
                new=AsyncMock(side_effect=AssertionError("Gemini must not be called for empty input")),
            ):
                return await store_kb_records([], TEST_COMPANY_CODE, TEST_CONNECTION_ID)

        result = _run(_run_test())
        assert result["total_records"] == 0
        assert result["stored_records"] == 0

    def test_fatal_error_is_subclass_of_exception(self):
        """GeminiEmbeddingFatalError must be catchable as a plain Exception."""
        err = GeminiEmbeddingFatalError("test message")
        assert isinstance(err, Exception)
        assert "test message" in str(err)

    def test_original_cause_chained_via_from(self, sample_records):
        """The original exception must be chained (__cause__) on GeminiEmbeddingFatalError."""
        original = Exception("original cause")
        mock_qdrant = AsyncMock()

        async def _run_test():
            with patch(
                "knowledge_base.storage.qdrant_kb_store.get_gemini_embeddings",
                new=AsyncMock(side_effect=original),
            ):
                with patch("knowledge_base.storage.qdrant_kb_store.init_kb_collection", new=AsyncMock()):
                    with patch(
                        "knowledge_base.storage.qdrant_kb_store.get_qdrant_client_async",
                        new=AsyncMock(return_value=mock_qdrant),
                    ):
                        with patch(
                            "knowledge_base.storage.qdrant_kb_store.get_kb_collection_stats",
                            new=AsyncMock(return_value={"points_count": 0, "status": "green"}),
                        ):
                            await store_kb_records(sample_records, TEST_COMPANY_CODE, TEST_CONNECTION_ID)

        try:
            _run(_run_test())
            pytest.fail("Expected GeminiEmbeddingFatalError to be raised")
        except GeminiEmbeddingFatalError as exc:
            assert exc.__cause__ is original, (
                "GeminiEmbeddingFatalError must chain the original exception via 'raise ... from e'"
            )
