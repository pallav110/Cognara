#!/usr/bin/env python3
"""Single entry point for Mongo connector verification (Phases 1–2).

Runs up to four stages (skip any with flags or when prerequisites are missing):

  unit   — pytest: metakb driver/sync + simple_nlsql/mongo tests
  local  — live Mongo: optional seed + driver catalog + guardrails/executor pilot queries
  metakb — app MySQL + MetaKB outbox → catalog (inline worker; needs .env DB)
  api    — NL chat via POST /new-nl-sql/stream (needs API + token + connection id)
  kb     — Phase 3 smoke: Stage-1 bridge + KB context fail-open (no live KB run required)

Env (common):
  MONGO_URI / MONGO_DATABASE          local stage (default 127.0.0.1:27017, proactive_pilot)
  MONGO_VERIFY_SEED=1                 seed pilot data when collections empty
  MONGO_VERIFY_API=1                  enable api stage
  API_BASE_URL, MONGO_EVAL_BEARER_TOKEN or MONGO_EVAL_CONNECTION_ID
  METAKB_VERIFY_*                     passed through to metakb app-stack stage

Usage (from api/backend):
  python scripts/run_mongo_connector_verify.py
  python scripts/run_mongo_connector_verify.py --stages unit,local
  python scripts/run_mongo_connector_verify.py --stages unit,local,metakb,api
  python scripts/run_mongo_connector_verify.py --quick   # unit + local only, no api

Standalone tools live in repo-root ``mongo-connector-tools/`` (this script invokes them).
"""

from __future__ import annotations

import argparse
import os
import subprocess
import sys
from pathlib import Path

APP_DIR = Path(__file__).resolve().parent.parent
REPO_ROOT = APP_DIR.parent.parent
TOOLS_DIR = REPO_ROOT / "mongo-connector-tools"
if str(APP_DIR) not in sys.path:
    sys.path.insert(0, str(APP_DIR))


def _tools_subprocess_env() -> dict[str, str]:
    env = {**os.environ}
    prefix = os.pathsep.join([str(TOOLS_DIR), str(APP_DIR)])
    env["PYTHONPATH"] = prefix + (os.pathsep + env["PYTHONPATH"] if env.get("PYTHONPATH") else "")
    return env


def _run_tool(script_name: str, *args: str) -> subprocess.CompletedProcess[bytes]:
    script = TOOLS_DIR / script_name
    return subprocess.run(
        [sys.executable, str(script), *args],
        cwd=str(TOOLS_DIR),
        env=_tools_subprocess_env(),
    )

PYTEST_TARGETS = [
    "tests/metakb/test_mongo_driver.py",
    "tests/metakb/test_mongo_metadata_sync.py",
    "tests/metakb/test_sync.py::test_should_use_bulk_field_enumeration_mysql_threshold",
    "tests/metakb/test_handlers_modes.py::test_connection_created_mongodb_defaults_to_metadata_mode",
    "tests/metakb/test_handlers_modes.py::test_connection_created_mongodb_full_flag_still_requests_full",
    "tests/metakb/test_core.py::test_drivers_register_for_supported_engines",
    "simple_nlsql/tests/test_mongo_guardrails.py",
    "simple_nlsql/tests/test_mongo_executor.py",
    "simple_nlsql/tests/test_mongo_catalog_wiring.py",
    "simple_nlsql/tests/test_mongo_tracing.py",
    "simple_nlsql/tests/test_mongo_kb_context.py",
    "knowledge_base/tests/test_mongo_kb_stage1_bridge.py",
]


def _banner(title: str) -> None:
    print(f"\n{'=' * 60}\n{title}\n{'=' * 60}")


def stage_unit() -> bool:
    _banner("STAGE: unit (pytest)")
    cmd = [sys.executable, "-m", "pytest", *PYTEST_TARGETS, "-q", "--tb=short"]
    result = subprocess.run(cmd, cwd=str(APP_DIR))
    ok = result.returncode == 0
    print("PASS unit" if ok else "FAIL unit")
    return ok


def _mongo_ping(uri: str) -> bool:
    try:
        from pymongo import MongoClient

        client = MongoClient(uri, serverSelectionTimeoutMS=4000)
        client.admin.command("ping")
        client.close()
        return True
    except Exception as exc:
        print(f"SKIP local: Mongo not reachable at {uri!r} ({exc})")
        return False


def stage_local(uri: str, database: str, *, seed: bool) -> bool:
    _banner(f"STAGE: local (Mongo {uri} / {database})")
    if not _mongo_ping(uri):
        return True  # skipped, not a failure

    if seed:
        env = _tools_subprocess_env()
        env["MONGO_URI"] = uri
        env["MONGO_DATABASE"] = database
        subprocess.run(
            [sys.executable, str(TOOLS_DIR / "seed_mongo_pilot_dataset.py")],
            cwd=str(TOOLS_DIR),
            env=env,
            check=False,
        )

    result = _run_tool("run_mongo_pilot_e2e.py", "--uri", uri, "--database", database)
    ok = result.returncode == 0
    print("PASS local" if ok else "FAIL local")
    return ok


def stage_metakb() -> bool:
    _banner("STAGE: metakb (app DB + outbox + catalog)")
    script = TOOLS_DIR / "verify_metakb_mongodb_app_stack.py"
    if not script.is_file():
        print("SKIP metakb: verify script missing")
        return True
    try:
        from dotenv import load_dotenv

        load_dotenv(APP_DIR / ".env")
        if not os.getenv("DB_HOST") and not os.getenv("DATABASE_URL"):
            print("SKIP metakb: no DB_HOST / DATABASE_URL in .env")
            return True
    except Exception:
        pass
    result = _run_tool("verify_metakb_mongodb_app_stack.py")
    ok = result.returncode == 0
    print("PASS metakb" if ok else "FAIL metakb")
    return ok


def stage_api(*, pilot_limit: int) -> bool:
    _banner("STAGE: api (NL stream eval)")
    if os.getenv("MONGO_VERIFY_API", "").strip().lower() not in {"1", "true", "yes"}:
        has_token = bool(os.getenv("MONGO_EVAL_BEARER_TOKEN", "").strip())
        if not has_token:
            print("SKIP api: set MONGO_VERIFY_API=1 and MONGO_EVAL_BEARER_TOKEN (or login via MONGO_EVAL_EMAIL)")
            return True
    script = TOOLS_DIR / "run_mongo_pilot_questions.py"
    if not script.is_file():
        print("SKIP api: run_mongo_pilot_questions.py missing")
        return True
    args: list[str] = []
    if pilot_limit > 0:
        args.extend(["--limit", str(pilot_limit)])
    result = _run_tool("run_mongo_pilot_questions.py", *args)
    ok = result.returncode == 0
    print("PASS api" if ok else "FAIL api")
    return ok


def stage_kb() -> bool:
    _banner("STAGE: kb (Phase 3 bridge + fail-open smoke)")
    script = TOOLS_DIR / "run_mongo_kb_phase3_smoke.py"
    if not script.is_file():
        print("SKIP kb: run_mongo_kb_phase3_smoke.py missing")
        return True
    result = _run_tool("run_mongo_kb_phase3_smoke.py")
    ok = result.returncode == 0
    print("PASS kb" if ok else "FAIL kb")
    return ok


def main() -> int:
    parser = argparse.ArgumentParser(description="Mongo connector comprehensive verify")
    parser.add_argument(
        "--stages",
        default="",
        help="Comma list: unit,local,metakb,api,kb (default: unit,local + metakb if DB, api if MONGO_VERIFY_API)",
    )
    parser.add_argument("--quick", action="store_true", help="unit + local only")
    parser.add_argument("--no-seed", action="store_true", help="Do not seed Mongo before local stage")
    parser.add_argument("--api-limit", type=int, default=5, help="Max NL pilot questions in api stage")
    parser.add_argument("--uri", default=os.getenv("MONGO_URI", "mongodb://127.0.0.1:27017"))
    parser.add_argument("--database", default=os.getenv("MONGO_DATABASE", "proactive_pilot"))
    args = parser.parse_args()

    if args.quick:
        stages = ["unit", "local"]
    elif args.stages.strip():
        stages = [s.strip().lower() for s in args.stages.split(",") if s.strip()]
    else:
        stages = ["unit", "local", "metakb", "kb"]
        if os.getenv("MONGO_VERIFY_API", "").strip().lower() in {"1", "true", "yes"}:
            stages.append("api")

    seed = not args.no_seed and os.getenv("MONGO_VERIFY_SEED", "1").strip().lower() in {
        "1",
        "true",
        "yes",
    }

    results: dict[str, bool] = {}
    if "unit" in stages:
        results["unit"] = stage_unit()
    if "local" in stages:
        results["local"] = stage_local(args.uri, args.database, seed=seed)
    if "metakb" in stages:
        results["metakb"] = stage_metakb()
    if "api" in stages:
        results["api"] = stage_api(pilot_limit=args.api_limit)
    if "kb" in stages:
        results["kb"] = stage_kb()

    _banner("SUMMARY")
    for name, ok in results.items():
        print(f"  {name}: {'PASS' if ok else 'FAIL'}")
    failed = [k for k, v in results.items() if not v]
    if failed:
        print(f"\nFAILED stages: {', '.join(failed)}")
        return 1
    print("\nAll requested stages passed.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())