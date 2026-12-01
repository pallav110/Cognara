"""
Agent 0 — Capability Detector (Pipeline Gate)

Analyzes DDL schema validity and SOP content to decide which downstream
agents should run.

DDL check:
  Binary — CREATE TABLE/VIEW/INDEX present → pipeline runs, else halt.
  No keyword scoring. No float thresholds.

SOP check (only when SOP provided):
  LLM-as-judge per 15K chunk, parallel via asyncio.gather.
  OR aggregation across chunks: any chunk True → dim True.
  Output: sop_flags {dim: bool}

Always-run agents (1, 2, 3, 8, 9, 12) — not gated by this agent.
Conditional agents (4, 5, 6, 7, 10) — gated by sop_flags.
No SOP → no LLM call, all conditional agents False.
"""
from __future__ import annotations

import asyncio
import hashlib
import logging
import re
from typing import Any, Dict, List

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Capability dimensions
# ---------------------------------------------------------------------------

_DIMS = ("metrics", "constraints", "derived_logic", "role_mapping",
         "flows", "business_rules", "kpis")

# ---------------------------------------------------------------------------
# DDL schema syntax check
# ---------------------------------------------------------------------------

_SCHEMA_SYNTAX = re.compile(
    r"CREATE\s+(TABLE|VIEW|INDEX|UNIQUE\s+INDEX|OR\s+REPLACE\s+VIEW)",
    re.IGNORECASE,
)


def _has_valid_schema(ddl: str) -> bool:
    if not ddl or not ddl.strip():
        return False
    return bool(_SCHEMA_SYNTAX.search(ddl))


# ---------------------------------------------------------------------------
# SOP chunking for scoring (15K chars, 1K overlap — smaller than extraction)
# ---------------------------------------------------------------------------

_SCORE_CHUNK_SIZE    = 15_000
_SCORE_CHUNK_OVERLAP = 1_000
_MAX_CHUNKS          = 20   # cap to bound LLM call count on huge docs


def _chunk_sop_for_scoring(sop: str) -> List[str]:
    from knowledge_base.utils.sop_chunker import prepare_sop_chunks
    chunks = prepare_sop_chunks(
        sop,
        chunk_size=_SCORE_CHUNK_SIZE,
        overlap=_SCORE_CHUNK_OVERLAP,
    )
    if len(chunks) > _MAX_CHUNKS:
        logger.warning(
            "Agent 0: SOP produced %d chunks, capping at %d for scoring",
            len(chunks), _MAX_CHUNKS,
        )
        chunks = chunks[:_MAX_CHUNKS]
    return chunks


# ---------------------------------------------------------------------------
# LLM judge prompt
# ---------------------------------------------------------------------------

_CHUNK_JUDGE_PROMPT = """\
You are evaluating a business document to detect which data capabilities are present.
This document may be from any industry: retail, manufacturing, SaaS, healthcare, finance, HR, logistics, ERP, or any other domain.

Answer true or false for each capability based ONLY on explicit evidence in the text.
Do NOT infer. Do NOT assume. Answer true ONLY if the content clearly and explicitly
demonstrates the capability with concrete examples, named fields, formulas, or specific rules.

DOCUMENT CHUNK:
{chunk_text}

CAPABILITY QUESTIONS:

metrics
  Does this chunk contain explicit numeric formulas, calculation rules, aggregation
  definitions, or rate computations tied to specific named business fields?
  TRUE examples (any domain):
    [Retail/ERP]      "Revenue = qty x unit_price - discounts"
    [Finance]         "Gross margin = (revenue - COGS) / revenue x 100"
    [Lending]         "EMI = P x r x (1+r)^n / ((1+r)^n - 1)"
    [HR]              "Utilization rate = actual_hours_billed / total_available_hours x 100"
    [Logistics]       "Freight cost = base_rate x weight_kg + fuel_surcharge x distance_km"
    [Healthcare]      "Bed occupancy rate = occupied_beds / total_beds x 100"
    [SaaS]            "MRR = sum of all active subscription monthly amounts"
    [Manufacturing]   "OEE = Availability x Performance x Quality"
    [Accounting]      "Net payment = invoice_total - advance_paid - tax_deduction"
  FALSE examples:
    "Record the sales amount"
    "Track totals for reporting"
    "Measure performance against targets"
    "Calculate as needed"
    "The system computes values automatically"
    "Values are derived from transaction data"

constraints
  Does this chunk contain explicit rules that restrict what is allowed, required,
  or forbidden, with specific named conditions, thresholds, or field-level validations?
  TRUE examples (any domain):
    [ERP/Sales]       "Orders above $10,000 require VP approval before processing"
    [Banking]         "Credit limit cannot exceed 3x the customer's monthly net income"
    [Accounting]      "Backdating entries is not permitted beyond the last closed fiscal period"
    [Procurement]     "A purchase order must be raised before any vendor payment is released"
    [Healthcare]      "Prescriptions for Schedule H drugs require a registered practitioner's ID"
    [HR]              "Employees on probation cannot apply for internal transfers or promotions"
    [Logistics]       "Shipment cannot be initiated if the customer has overdue balance older than 60 days"
    [SaaS]            "Trial accounts are limited to 3 users and 1 GB storage; upgrade required beyond that"
    [Manufacturing]   "Batch release requires QC sign-off; batches with rejection rate > 5% must be quarantined"
  FALSE examples:
    "Follow company guidelines"
    "Ensure accuracy in all entries"
    "Mandatory review before submission"
    "Approvals are required as per policy"
    "Exceptions must be handled properly"
    "Compliance is the responsibility of all staff"

derived_logic
  Does this chunk contain conditional field derivations, IF/CASE logic, or named
  output fields computed from multiple input conditions?
  TRUE examples (any domain):
    [ERP]             "Status = Overdue IF due_date < today AND payment_status != Paid"
    [CRM]             "Lead score = 10 IF company_size > 500, +5 IF industry = target_vertical, +3 IF demo_attended"
    [Logistics]       "Delivery SLA = 1 day IF region = local, 3 days IF domestic, 7 days IF international"
    [HR]              "Leave balance = annual_entitlement - leaves_taken + carried_forward, capped at 30 days"
    [Finance]         "Risk rating = High IF credit_score < 600, Medium IF 600-750, Low IF > 750"
    [Healthcare]      "Triage priority = 1 IF vitals_critical = true, 2 IF pain_score >= 7, 3 otherwise"
    [SaaS]            "Plan tier = Enterprise IF seats > 100, Business IF 20-100, Starter IF < 20"
    [Manufacturing]   "Quality grade = A IF defect_ppm < 100, B IF 100-500, C IF > 500, Reject IF > 1000"
    [Insurance]       "Premium multiplier = 1.5 IF age > 55 AND smoker = true, 1.2 IF age > 55, else 1.0"
  FALSE examples:
    "Calculate based on inputs"
    "Determine status automatically"
    "Derive the category from context"
    "The field is updated when conditions change"
    "Logic applied as appropriate"
    "Computed by the system"

role_mapping
  Does this chunk contain named organizational roles with explicit permission
  boundaries, approval authority limits, or field-level access controls?
  TRUE examples (any domain):
    [Sales/ERP]       "Sales Manager: approve orders up to $50,000; above that requires VP sign-off"
    [Finance]         "Finance team only: edit cost, margin, and tax fields; read-only for others"
    [HR]              "HR Manager: view salary_band and CTC; Recruiter: view designation and joining_date only"
    [Healthcare]      "Attending Physician: prescribe and modify treatment plan; Nurse: administer and document only"
    [Procurement]     "Buyer: create RFQ up to $5,000; Senior Buyer: up to $50,000; CFO: above $50,000"
    [Logistics]       "Warehouse Supervisor: approve stock adjustments up to 100 units; above requires Operations Head"
    [SaaS/IT]         "Admin: full access; Manager: read + create; Member: read-only on shared dashboards"
    [Banking]         "Relationship Manager: view KYC and account summary; Credit Officer: view and modify credit limit"
    [Legal]           "Legal Counsel: edit contract_terms; Business Head: approve; others: view only"
  FALSE examples:
    "Manager reviews the record"
    "Responsible party handles it"
    "Assigned to the relevant representative"
    "Team members have appropriate access"
    "Roles are defined in the HR system"
    "Access is granted based on job function"

flows
  Does this chunk contain a named process with explicit stage names, transition
  conditions, or a lifecycle sequence with defined start and terminal states?
  TRUE examples (any domain):
    [ERP/Sales]       "Draft -> Submitted -> Under Review -> Approved -> In Production -> Shipped -> Invoiced -> Closed"
    [Procurement]     "PR Raised -> HOD Approval -> Finance Check -> PO Issued -> GRN -> Invoice Match -> Payment"
    [HR]              "Job Posted -> Screening -> Technical Interview -> HR Round -> Offer -> Joining / Declined"
    [Healthcare]      "Registration -> Triage -> Consultation -> Investigation -> Diagnosis -> Treatment -> Discharge"
    [SaaS support]    "Ticket Open -> Assigned -> In Progress -> Pending Customer -> Resolved -> Closed / Reopened"
    [Banking/Loans]   "Application -> Document Verification -> Credit Assessment -> Approval -> Disbursement -> Active -> Closed"
    [Manufacturing]   "Order Received -> BOM Exploded -> Material Issued -> WIP -> QC Inspection -> Pass/Fail -> Dispatch"
    [Insurance]       "Claim Filed -> Field Survey -> Assessment -> Approved / Rejected -> Settlement -> Closed"
    [Real Estate]     "Enquiry -> Site Visit -> Negotiation -> Agreement -> Payment Schedule -> Registration -> Possession"
  FALSE examples:
    "Goes through an approval process"
    "Follows a multi-step workflow"
    "The record progresses through stages"
    "Status is updated at each step"
    "Process is managed by the operations team"
    "Workflow is configured in the system"

business_rules
  Does this chunk contain named policies, SLA thresholds, tier classifications,
  compliance mandates, or exception criteria with specific quantitative or
  categorical criteria?
  TRUE examples (any domain):
    [ERP/Sales]       "Tier 1 customers: 30-day net terms, 5% volume discount, dedicated account manager"
    [IT/Support]      "Priority-1 incidents: 1-hour response, 4-hour resolution SLA. P2: 4-hour response, 8-hour resolution."
    [Finance]         "All journal entries above $50K require dual approval and must be posted before day-end cut-off"
    [Healthcare]      "Controlled substances must be dispensed only against a verified e-prescription; verbal orders not accepted"
    [HR]              "Separation notice period: Band A = 90 days, Band B = 60 days, Band C = 30 days"
    [Lending]         "Loans above $100K require credit committee approval; collateral valuation report mandatory"
    [SaaS]            "Accounts with 3 consecutive failed payments are suspended; reactivation requires full arrears clearance"
    [Logistics]       "Cold-chain shipments must maintain 2-8 C; any temperature breach auto-raises a deviation report"
    [Manufacturing]   "ISO 9001 requires traceability for all Batch A materials; retention period minimum 5 years"
  FALSE examples:
    "Follow company policy at all times"
    "Comply with applicable regulations"
    "Escalate if needed"
    "Handle exceptions per standard procedure"
    "Rules are documented in the policy manual"
    "Compliance is mandatory for all staff"

kpis
  Does this chunk contain named KPIs or performance indicators with specific
  numeric targets, benchmarks, measurement periods, or scoring formulas tied
  to measurable business outcomes?
  TRUE examples (any domain):
    [ERP/Ops]         "Order Fulfillment Rate target: > 95% monthly; below 90% triggers operational review"
    [CX/Support]      "CSAT score benchmark: >= 4.2 / 5 per quarter; NPS target: >= 50"
    [SaaS]            "Monthly churn rate must stay below 2%; ARR growth target >= 30% YoY"
    [HR]              "Time-to-hire target: <= 30 days for Bands A-B, <= 45 days for Band C and above"
    [Finance]         "DSO (Days Sales Outstanding) target: <= 45 days; above 60 days triggers credit hold review"
    [Manufacturing]   "First-pass yield target: >= 97%; below 94% for two consecutive weeks triggers RCA"
    [Logistics]       "On-time delivery: >= 98% for Tier-1 customers, >= 95% overall; reviewed weekly"
    [Healthcare]      "Bed turnover rate target: >= 4.5 per month per ward; below 3.5 triggers capacity planning"
    [Sales]           "Sales rep quota attainment: 80% of reps must achieve >= 100% of monthly quota"
    [Banking]         "NPA ratio must stay below 3%; provisions to be raised within 30 days of classification"
  FALSE examples:
    "Track performance against targets"
    "Meet expectations set by management"
    "Monitor progress regularly"
    "Improve results over time"
    "KPIs are reviewed in management meetings"
    "Performance is evaluated annually"

OUTPUT - JSON only. No explanation. No markdown. No trailing text.
{"metrics": false, "constraints": false, "derived_logic": false, "role_mapping": false, "flows": false, "business_rules": false, "kpis": false}"""

_ALL_FALSE: Dict[str, bool] = {dim: False for dim in _DIMS}


# ---------------------------------------------------------------------------
# LLM judge — single chunk
# ---------------------------------------------------------------------------

async def _judge_chunk(chunk: str) -> Dict[str, bool]:
    from knowledge_base.utils.llm_provider import get_llm_lite
    from knowledge_base.models.agent_outputs import SOPFlags
    try:
        structured_llm = get_llm_lite().with_structured_output(
            SOPFlags,
            method="function_calling",
        )
    except RuntimeError:
        raise  # Config errors (missing API key) must not be silently hidden
    try:
        prompt = _CHUNK_JUDGE_PROMPT.replace("{chunk_text}", chunk)
        result: SOPFlags = await structured_llm.ainvoke(prompt)
        return result.model_dump()
    except Exception as exc:
        logger.warning("Agent 0: LLM judge failed for chunk (len=%d): %s", len(chunk), exc)
        return dict(_ALL_FALSE)


# ---------------------------------------------------------------------------
# LLM judge — all chunks, parallel, OR aggregation
# ---------------------------------------------------------------------------

async def _judge_all_chunks(chunks: List[str]) -> Dict[str, bool]:
    tasks = [_judge_chunk(c) for c in chunks]
    raw = await asyncio.gather(*tasks, return_exceptions=True)

    valid: List[Dict[str, bool]] = []
    config_errors: List[RuntimeError] = []
    for i, r in enumerate(raw):
        if isinstance(r, RuntimeError):
            # Config error (missing API key) — surface it, don't hide
            config_errors.append(r)
        elif isinstance(r, Exception):
            logger.warning("Agent 0: chunk %d raised exception during gather: %s", i, r)
            valid.append(dict(_ALL_FALSE))
        else:
            valid.append(r)

    if config_errors and not valid:
        # Every chunk failed due to misconfiguration — re-raise so caller sees the error
        raise config_errors[0]

    if config_errors and valid:
        # Partial config failure — some chunks ran, results may be incomplete
        logger.warning(
            "Agent 0: %d/%d chunks failed with config error (%s); "
            "results from remaining %d chunks used — sop_flags may be incomplete",
            len(config_errors), len(raw), config_errors[0], len(valid),
        )

    # OR aggregation: any chunk True → dim True
    return {
        dim: any(r.get(dim, False) for r in valid)
        for dim in _DIMS
    }


# ---------------------------------------------------------------------------
# Trigger decisions — 5 conditional agents only (8+9 are always-run)
# ---------------------------------------------------------------------------

def _build_trigger_decisions(sop_flags: Dict[str, bool], has_sop: bool) -> Dict[str, bool]:
    """Semantic agents always run. SOP enriches extraction; it never gates execution."""
    del sop_flags  # content flags are advisory only; schema-only must still run
    return {
        "run_agent4_constraints": True,
        "run_agent5_metrics": True,
        "run_agent6_derived_logic": True,
        "run_agent7_business_rules": True,
        "run_agent10_kpis": True,
        # Backup path if Agent 5 still returns empty after schema-only run
        "run_schema_metric_inference": not has_sop,
    }


# ---------------------------------------------------------------------------
# Input hash
# ---------------------------------------------------------------------------

def _compute_input_hash(ddl: str, sop: str) -> str:
    content = (ddl or "") + "|" + (sop or "")
    return hashlib.md5(content.encode("utf-8")).hexdigest()


# ---------------------------------------------------------------------------
# Agent 0 — main entry point
# ---------------------------------------------------------------------------

async def agent0_capability_detector(state: dict) -> dict:
    """
    Pipeline gate. Validates DDL schema, judges SOP content, sets trigger decisions.
    Halts if DDL has no valid schema syntax (CREATE TABLE/VIEW/INDEX).
    """
    ddl = state.get("ddl", "") or ""
    sop = state.get("sop", "") or ""
    has_sop = bool(sop.strip())

    logger.info(
        "Agent 0 INPUT  ddl_len=%d  sop_len=%d  has_sop=%s",
        len(ddl), len(sop), has_sop,
    )

    state["input_hash"] = _compute_input_hash(ddl, sop)

    # ── DDL validity — binary check, no scoring ─────────────────────────
    ddl_valid = _has_valid_schema(ddl)
    logger.info("Agent 0: ddl_valid=%s", ddl_valid)

    # ── SOP: LLM judge per chunk (only if SOP present) ──────────────────
    sop_flags: Dict[str, bool] = dict(_ALL_FALSE)
    sop_chunk_count = 0

    if has_sop:
        chunks = _chunk_sop_for_scoring(sop)
        sop_chunk_count = len(chunks)
        logger.info("Agent 0: SOP chunked into %d scoring chunks", sop_chunk_count)
        if chunks:
            sop_flags = await _judge_all_chunks(chunks)
            logger.info("Agent 0: sop_flags=%s", sop_flags)
    else:
        logger.info("Agent 0: no SOP — skipping LLM judge, all sop_flags False")

    # ── Trigger decisions ────────────────────────────────────────────────
    trigger_decisions = _build_trigger_decisions(sop_flags, has_sop)
    triggered = [k for k, v in trigger_decisions.items() if v]
    logger.info("Agent 0: triggered conditional agents=%s", triggered or "none")

    # ── Write capabilitymap ──────────────────────────────────────────────
    state["capabilitymap"] = {
        "sop_flags":         sop_flags,
        "ddl_valid":         ddl_valid,
        "has_sop":           has_sop,
        "trigger_decisions": trigger_decisions,
        "sop_chunk_count":   sop_chunk_count,
        "sop_chars":         len(sop),
    }

    # ── Halt gate ────────────────────────────────────────────────────────
    if not ddl_valid:
        reason = (
            "no DDL provided" if not ddl.strip()
            else "no schema syntax found in DDL (expected CREATE TABLE/VIEW/INDEX)"
        )
        state["halt"]  = True
        state["error"] = f"Agent 0: pipeline halted — {reason}"
        logger.warning("Agent 0: HALT — %s", reason)
    else:
        state["halt"]  = False
        state["error"] = None  # clear any stale error from a previous (failed) run

    return state
