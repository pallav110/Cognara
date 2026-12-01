"""Skip guards for live KB / Qdrant integration tests."""

from __future__ import annotations

import os
import urllib.error
import urllib.request


def qdrant_reachable(url: str, *, timeout_seconds: float = 2.0) -> bool:
    base = str(url or "").strip().rstrip("/")
    if not base:
        return False
    try:
        with urllib.request.urlopen(f"{base}/healthz", timeout=timeout_seconds) as resp:
            return int(getattr(resp, "status", 0) or 0) == 200
    except (urllib.error.URLError, OSError, ValueError):
        return False


def _opt_in() -> bool:
    return os.environ.get("RUN_JEFF_KB_INTEGRATION_TESTS", "").strip().lower() in {
        "1",
        "true",
        "yes",
    }


def jeff_kb_integration_enabled(qdrant_url: str) -> bool:
    """True when the live Jeff KB tests can actually run.

    The tests need a reachable Qdrant *and* the ingested KB data for the
    configured company and connection. A reachable Qdrant alone is not
    enough: in Docker the Qdrant service is up but the MAVEN_VIGN KB was
    never ingested, so the guard let 40 tests run against an empty store
    and fail.

    The explicit opt-in still wins, for a run that has ingested the data.
    """
    if _opt_in():
        return True
    if not qdrant_reachable(qdrant_url):
        return False
    return _kb_data_present(qdrant_url)


def _kb_data_present(qdrant_url: str) -> bool:
    """True when a KB collection for the configured company exists.

    The KB lives in `knowledge_base_{company_code}`; a collection with that
    name means the data was ingested.
    """
    company_code = (
        os.environ.get("GOVERNED_KB_COMPANY_CODE")
        or os.environ.get("KB_TEST_COMPANY_CODE")
        or "MAVEN_VIGN"
    )
    base = str(qdrant_url or "").strip().rstrip("/")
    if not base:
        return False
    safe = "".join(ch if ch.isalnum() or ch in "-_" else "_" for ch in company_code)
    collection = f"knowledge_base_{safe}"
    try:
        with urllib.request.urlopen(
            f"{base}/collections/{collection}", timeout=2.0
        ) as resp:
            return int(getattr(resp, "status", 0) or 0) == 200
    except (urllib.error.URLError, OSError, ValueError):
        return False
