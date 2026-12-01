"""Runner failure handling — batch must continue; failures are typed."""
import json
from pathlib import Path
from unittest.mock import patch

from document_intelligence.models import GoldSpec, ManifestEntry
from document_intelligence import run_benchmark as rb


def test_run_parse_in_worker_timeout(tmp_path: Path):
    with patch.object(rb.subprocess, "run", side_effect=rb.subprocess.TimeoutExpired(cmd="x", timeout=1)):
        result = rb.run_parse_in_worker(
            path=tmp_path / "missing.pdf",
            document_id="d1",
            work_dir=tmp_path / "work",
            timeout_s=1,
            warm=False,
        )
    assert result["success"] is False
    assert result["failure_kind"] == "timeout"


def test_run_parse_in_worker_missing_output(tmp_path: Path):
    class FakeProc:
        returncode = 1
        stdout = "nope"
        stderr = "boom"

    with patch.object(rb.subprocess, "run", return_value=FakeProc()):
        result = rb.run_parse_in_worker(
            path=tmp_path / "a.pdf",
            document_id="d1",
            work_dir=tmp_path / "work",
            timeout_s=5,
            warm=False,
        )
    assert result["success"] is False
    assert result["failure_kind"] == "missing_output"


def test_run_parse_in_worker_passes_warm_flag(tmp_path: Path):
    work = tmp_path / "work"
    work.mkdir()
    seen = {}

    class FakeProc:
        returncode = 0
        stdout = ""
        stderr = ""

    def fake_run(cmd, **kwargs):
        seen["cmd"] = cmd
        payload = {
            "success": True,
            "failure_kind": None,
            "timing": {
                "setup_seconds": 0.1,
                "cold_parse_seconds": 1.0,
                "warm_parse_seconds": 0.4,
            },
            "peak_rss_mb": 12.0,
            "parsed": {
                "document_id": "d1",
                "filename": "a.pdf",
                "parser_name": "docling",
                "errors": [],
            },
            "env": {"run_group": "cpu"},
        }
        Path(cmd[cmd.index("--worker-out") + 1]).write_text(json.dumps(payload), encoding="utf-8")
        return FakeProc()

    with patch.object(rb.subprocess, "run", side_effect=fake_run):
        result = rb.run_parse_in_worker(
            path=tmp_path / "a.pdf",
            document_id="d1",
            work_dir=work,
            timeout_s=5,
            warm=True,
        )
    assert "--worker-warm" in seen["cmd"]
    assert result["timing"]["warm_parse_seconds"] == 0.4


def test_benchmark_continues_on_missing_input(tmp_path: Path):
    manifest = tmp_path / "manifest.json"
    manifest.write_text(
        json.dumps(
            [
                {
                    "id": "gone",
                    "path": "nope.pdf",
                    "gold": {"notes": "missing on purpose"},
                }
            ]
        ),
        encoding="utf-8",
    )
    out = tmp_path / "reports"
    path = rb.run_benchmark(
        manifest_path=manifest,
        out_dir=out,
        timeout_s=5,
        warm=False,
        base_dir=tmp_path,
    )
    report = json.loads(path.read_text(encoding="utf-8"))
    assert report["engine"] == "docling"
    assert report["status"] == "complete"
    assert "same DocumentConverter" in report["warm_definition"]
    assert report["documents"][0]["failure_kind"] == "missing_input"
    assert (path.parent / f"{report['run_id']}.md").exists()
    assert (path.parent / "per_doc" / "gone.json").exists()


def test_incremental_per_doc_written_before_later_failure(tmp_path: Path):
    """A later stuck/timeout doc must not erase an earlier completed result."""
    (tmp_path / "a.pdf").write_bytes(b"%PDF-1.4")
    manifest = tmp_path / "manifest.json"
    manifest.write_text(
        json.dumps(
            [
                {"id": "first", "path": "a.pdf", "gold": {}},
                {"id": "second", "path": "a.pdf", "gold": {}},
            ]
        ),
        encoding="utf-8",
    )

    calls = {"n": 0}

    class FakeProc:
        returncode = 0
        stdout = ""
        stderr = ""

    def fake_run(cmd, **kwargs):
        calls["n"] += 1
        if calls["n"] == 1:
            payload = {
                "success": True,
                "timing": {"setup_seconds": 0.1, "cold_parse_seconds": 1.0},
                "peak_rss_mb": 10.0,
                "parsed": {
                    "document_id": "first",
                    "filename": "a.pdf",
                    "parser_name": "docling",
                    "pages_count": 1,
                    "errors": [],
                },
                "env": {"run_group": "cpu"},
            }
            Path(cmd[cmd.index("--worker-out") + 1]).write_text(
                json.dumps(payload), encoding="utf-8"
            )
            return FakeProc()
        raise rb.subprocess.TimeoutExpired(cmd=cmd, timeout=1)

    with patch.object(rb.subprocess, "run", side_effect=fake_run):
        path = rb.run_benchmark(
            manifest_path=manifest,
            out_dir=tmp_path / "reports",
            timeout_s=1,
            warm=False,
            base_dir=tmp_path,
        )

    run_dir = path.parent
    first = json.loads((run_dir / "per_doc" / "first.json").read_text(encoding="utf-8"))
    second = json.loads((run_dir / "per_doc" / "second.json").read_text(encoding="utf-8"))
    report = json.loads(path.read_text(encoding="utf-8"))
    assert first["success"] is True
    assert second["failure_kind"] == "timeout"
    assert report["status"] == "complete"
    assert report["completed_count"] == 2
    assert report["documents"][0]["success"] is True


def test_load_manifest_roundtrip(tmp_path: Path):
    p = tmp_path / "m.json"
    p.write_text(
        json.dumps([{"id": "a", "path": "a.pdf", "gold": {"must_find_tables": 2}}]),
        encoding="utf-8",
    )
    entries = rb.load_manifest(p)
    assert isinstance(entries[0], ManifestEntry)
    assert entries[0].gold.must_find_tables == 2
    assert isinstance(entries[0].gold, GoldSpec)
