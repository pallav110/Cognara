"""Isolated Docling parse failure mapping (timeout / OOM → public failure_kind)."""
from __future__ import annotations

from pathlib import Path
from unittest.mock import patch

import pytest

from document_intelligence.isolated_parse import (
    ParseIsolationError,
    _parse_timeout_s,
    parse_document_isolated,
)
from document_intelligence.models import ParsedDocument
from document_intelligence.observability import normalize_failure_kind, public_timing


@pytest.mark.parametrize(
    "raw,expected",
    [
        ("timeout", "timeout"),
        ("parse_timeout", "timeout"),
        ("parse_oom", "oom_or_killed"),
        ("signal_9", "oom_or_killed"),
        ("nonzero_exit", "parser_process_error"),
        ("missing_output", "invalid_parser_output"),
        ("corrupt_output", "invalid_parser_output"),
    ],
)
def test_normalize_failure_kind(raw, expected):
    assert normalize_failure_kind(raw) == expected


def test_public_timing_strips_absolute_paths():
    out = public_timing(
        {
            "request_id": "abc",
            "raw_path": "/tmp/secret/raw.json",
            "index_dir": "/data/doc_intel/co/job/a0/index",
            "parse_seconds": 1.2,
            "stderr_tail": "boom",
        }
    )
    assert out == {"request_id": "abc", "parse_seconds": 1.2}


def test_timeout_env_alias(monkeypatch):
    monkeypatch.delenv("DOC_INTEL_PARSE_TIMEOUT_S", raising=False)
    monkeypatch.setenv("DOC_INTEL_PARSE_TIMEOUT_SECONDS", "123")
    assert _parse_timeout_s() == 123


def test_parse_timeout_maps_to_isolation_error(tmp_path: Path):
    with patch(
        "document_intelligence.run_benchmark.run_parse_in_worker",
        return_value={
            "success": False,
            "failure_kind": "timeout",
            "wall_seconds": 1.2,
            "timeout_s": 1,
        },
    ):
        with pytest.raises(ParseIsolationError) as exc:
            parse_document_isolated(
                tmp_path / "x.pdf",
                document_id="j1",
                work_dir=tmp_path / "w",
                timeout_s=1,
            )
    assert exc.value.kind == "timeout"


def test_parse_signal_kill_maps_to_oom(tmp_path: Path):
    with patch(
        "document_intelligence.run_benchmark.run_parse_in_worker",
        return_value={
            "success": False,
            "failure_kind": "signal_9",
            "exit_code": -9,
            "wall_seconds": 0.5,
            "parsed": None,
        },
    ):
        with pytest.raises(ParseIsolationError) as exc:
            parse_document_isolated(
                tmp_path / "x.pdf",
                document_id="j1",
                work_dir=tmp_path / "w",
            )
    assert exc.value.kind == "oom_or_killed"


def test_exception_payload_surfaces_parsed_errors(tmp_path: Path):
    with patch(
        "document_intelligence.run_benchmark.run_parse_in_worker",
        return_value={
            "success": False,
            "failure_kind": "exception",
            "exit_code": 1,
            "parsed": {
                "document_id": "j1",
                "filename": "x.pdf",
                "parser_name": "docling",
                "errors": ["ModuleNotFoundError: No module named 'docling'"],
            },
            "traceback": "Traceback...\nModuleNotFoundError: No module named 'docling'\n",
            "stderr_tail": "",
        },
    ):
        with pytest.raises(ParseIsolationError) as exc:
            parse_document_isolated(
                tmp_path / "x.pdf",
                document_id="j1",
                work_dir=tmp_path / "w",
            )
    assert exc.value.kind == "parser_process_error"
    assert "docling" in str(exc.value).lower()


def test_missing_parsed_is_invalid_output(tmp_path: Path):
    with patch(
        "document_intelligence.run_benchmark.run_parse_in_worker",
        return_value={
            "success": True,
            "failure_kind": None,
            "exit_code": 0,
            "parsed": None,
        },
    ):
        with pytest.raises(ParseIsolationError) as exc:
            parse_document_isolated(
                tmp_path / "x.pdf",
                document_id="j1",
                work_dir=tmp_path / "w",
            )
    assert exc.value.kind == "invalid_parser_output"


def test_parse_success_returns_document(tmp_path: Path):
    parsed = ParsedDocument(
        document_id="j1",
        filename="x.pdf",
        parser_name="docling",
        pages_count=1,
        blocks=[],
    )
    with patch(
        "document_intelligence.run_benchmark.run_parse_in_worker",
        return_value={
            "success": True,
            "failure_kind": None,
            "exit_code": 0,
            "wall_seconds": 0.1,
            "peak_rss_mb": 100.0,
            "parsed": parsed.model_dump(),
            "raw_path": None,
            "timing": {"cold_parse_seconds": 0.1},
        },
    ):
        doc, raw, meta = parse_document_isolated(
            tmp_path / "x.pdf",
            document_id="j1",
            work_dir=tmp_path / "w",
        )
    assert doc.document_id == "j1"
    assert raw is None
    assert meta["parse_isolation"] is True
    assert meta["peak_rss_mb"] == 100.0
    assert meta["failure_kind"] is None
