#!/usr/bin/env python3
"""
Agent 0 live test — calls GET /test/agent0 with real credentials.
Verifies new capabilitymap shape: ddl_valid (bool), sop_flags (bool dict),
sop_chunk_count, trigger_decisions (5 conditional agents only).

Agents 8 + 9 are always-run — not in trigger_decisions.

Edit the constants below and run:
    py knowledge_base/tests/test_live_pipeline.py
"""
from __future__ import annotations

import os
import sys
import time

try:
    import requests
except ImportError:
    print("ERROR: pip install requests")
    sys.exit(1)

# ---------------------------------------------------------------------------
# Config — /test/agent0 is no-auth (routers/kb_testing.py)
# ---------------------------------------------------------------------------
BASE_URL = os.getenv("API_BASE", os.getenv("BASE_URL", "http://localhost:8002"))
BEARER_TOKEN = os.getenv("BEARER_TOKEN", "")  # optional; endpoint does not require auth

_GREEN  = "\033[92m"
_RED    = "\033[91m"
_YELLOW = "\033[93m"
_CYAN   = "\033[96m"
_BOLD   = "\033[1m"
_RESET  = "\033[0m"

def _ok(msg):   print(f"  {_GREEN}PASS{_RESET}  {msg}")
def _fail(msg): print(f"  {_RED}FAIL{_RESET}  {msg}")
def _info(msg): print(f"  {_CYAN}INFO{_RESET}  {msg}")


def run():
    url = f"{BASE_URL.rstrip('/')}/test/agent0"
    headers = {}
    if BEARER_TOKEN:
        headers["Authorization"] = f"Bearer {BEARER_TOKEN}"

    print(f"\n{_BOLD}{'='*65}{_RESET}")
    print(f"{_BOLD}  AGENT 0 LIVE TEST — LLM-as-Judge Design{_RESET}")
    print(f"{'='*65}")
    print(f"  URL     : {url}")
    print(f"  Input   : mavenerp.txt DDL + sales-production-lifecycle.txt SOP")
    print(f"{'='*65}\n")

    t0 = time.time()
    try:
        resp = requests.get(url, headers=headers, timeout=180)
    except Exception as exc:
        print(f"{_RED}REQUEST ERROR: {exc}{_RESET}")
        sys.exit(1)

    elapsed = round(time.time() - t0, 1)

    if resp.status_code != 200:
        print(f"{_RED}HTTP {resp.status_code}: {resp.text[:400]}{_RESET}")
        sys.exit(1)

    data = resp.json()
    cm   = data.get("capabilitymap", {})

    print(f"  Agent 0 completed in {elapsed}s\n")

    failures = 0
    passes   = 0

    def check(cond: bool, msg: str):
        nonlocal failures, passes
        if cond:
            _ok(msg)
            passes += 1
        else:
            _fail(msg)
            failures += 1

    # ── 1. Input sizes ───────────────────────────────────────────────────────
    print(f"{_BOLD}{'='*65}{_RESET}")
    print(f"{_BOLD}  1. INPUT SIZES{_RESET}")
    print(f"{'='*65}")
    ddl_chars = data.get("ddl_chars", 0)
    sop_chars = data.get("sop_chars", 0)
    _info(f"DDL chars         : {ddl_chars:,}")
    _info(f"SOP chars         : {sop_chars:,}")
    check(ddl_chars > 0, "DDL loaded (non-empty)")

    # ── 2. Pipeline gate ─────────────────────────────────────────────────────
    print()
    print(f"{_BOLD}{'='*65}{_RESET}")
    print(f"{_BOLD}  2. PIPELINE GATE{_RESET}")
    print(f"{'='*65}")
    halt      = data.get("summary", {}).get("halt", True)
    ddl_valid = cm.get("ddl_valid", False)
    has_sop   = cm.get("has_sop", False)
    chunk_count = cm.get("sop_chunk_count", 0)
    check(not halt,    "Pipeline did NOT halt")
    check(ddl_valid,   "DDL valid (schema syntax found)")
    _info(f"has_sop           = {has_sop}")
    _info(f"sop_chunk_count   = {chunk_count}")

    # ── 3. SOP flags (bool) ──────────────────────────────────────────────────
    print()
    print(f"{_BOLD}{'='*65}{_RESET}")
    print(f"{_BOLD}  3. SOP FLAGS (LLM-as-Judge — bool){_RESET}")
    print(f"{'='*65}")
    sop_flags = cm.get("sop_flags", {})
    dims = ("metrics", "constraints", "derived_logic", "role_mapping",
            "flows", "business_rules", "kpis")
    check(len(sop_flags) == 7, f"sop_flags has all 7 dims (got {len(sop_flags)})")
    print()
    print(f"  {'Dimension':<22}  {'Flag':>6}  {'Note'}")
    print(f"  {'-'*22}  {'-'*6}  {'-'*30}")
    for dim in dims:
        flag  = sop_flags.get(dim, False)
        note  = ""
        if dim in ("role_mapping", "flows"):
            note = "(diagnostic — agent always-run)"
        marker = f"{_GREEN}TRUE {_RESET}" if flag else f"{_YELLOW}false{_RESET}"
        print(f"  {dim:<22}  {marker}  {note}")

    # ── 4. Trigger decisions ─────────────────────────────────────────────────
    print()
    print(f"{_BOLD}{'='*65}{_RESET}")
    print(f"{_BOLD}  4. TRIGGER DECISIONS (5 conditional agents){_RESET}")
    print(f"{'='*65}")
    td = cm.get("trigger_decisions", {})
    _trigger_map = {
        "run_agent4_constraints":    ("Agent 4",  "Constraints",    "constraints"),
        "run_agent5_metrics":        ("Agent 5",  "Metrics",        "metrics"),
        "run_agent6_derived_logic":  ("Agent 6",  "Derived Logic",  "derived_logic"),
        "run_agent7_business_rules": ("Agent 7",  "Business Rules", "business_rules"),
        "run_agent10_kpis":          ("Agent 10", "KPIs",           "kpis"),
    }
    check(len(td) == 5, f"trigger_decisions has exactly 5 keys (got {len(td)})")
    check("run_agent8_role_mapping" not in td, "Agent 8 NOT in trigger_decisions (always-run)")
    check("run_agent9_flows"        not in td, "Agent 9 NOT in trigger_decisions (always-run)")
    print()
    for key, (agent, label, dim) in _trigger_map.items():
        decision = td.get(key, False)
        flag     = sop_flags.get(dim, False)
        status   = f"{_GREEN}TRIGGER{_RESET}" if decision else f"{_YELLOW}SKIP   {_RESET}"
        match    = "OK" if decision == flag else "!! MISMATCH"
        print(f"  {status}  {agent:<10} {label:<20} sop_flag={str(flag):<5}  {match}")
        # Consistency: trigger must agree with sop_flag when SOP present
        if has_sop:
            check(
                decision == flag,
                f"{agent} trigger ({decision}) matches sop_flags[{dim}] ({flag})",
            )

    # ── 5. Always-run agents note ────────────────────────────────────────────
    print()
    print(f"{_BOLD}{'='*65}{_RESET}")
    print(f"{_BOLD}  5. ALWAYS-RUN AGENTS (not gated){_RESET}")
    print(f"{'='*65}")
    _info("Agent 1  — Table extraction      (always)")
    _info("Agent 2  — Column intelligence   (always)")
    _info("Agent 3  — Relationship discovery(always)")
    _info("Agent 8  — Role mapping          (always — DDL schema sufficient)")
    _info("Agent 9  — Flows                 (always — DDL schema sufficient)")
    _info("Agent 12 — Validation            (always)")

    # ── Final verdict ────────────────────────────────────────────────────────
    total = passes + failures
    print()
    print(f"{_BOLD}{'='*65}{_RESET}")
    if failures == 0:
        print(f"{_BOLD}{_GREEN}  ALL {total} CHECKS PASSED{_RESET}")
    else:
        print(f"{_BOLD}{_RED}  {failures}/{total} CHECKS FAILED{_RESET}")
    print(f"{'='*65}\n")
    return failures


if __name__ == "__main__":
    sys.exit(1 if run() else 0)
