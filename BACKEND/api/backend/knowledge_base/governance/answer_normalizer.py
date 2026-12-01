"""Lite-LLM normalizer: turn free-text HITL answers into validator-safe payloads.

Defense in depth: lite LLM is a semantic translator only. Existing Pydantic models
and catalog/sqlglot validators are the source of truth.

Policy (product):
- Skip LLM when input is already valid (zero-latency bypass).
- Explicit deferrals ("idk", "you decide", …) → select needs_business_review when that option exists.
- On other ambiguous / unmappable NL: **hard fail** with an actionable message
  (do not invent schema; do not silently park unless the user explicitly deferred).
- Persist normalization audit (raw → normalized → validation_status).
"""
from __future__ import annotations

import asyncio
import logging
import re
from typing import Any, Dict, List, Optional, Sequence

from pydantic import BaseModel, Field

from knowledge_base.governance.expression_validator import (
    ExpressionValidationStatus,
    validate_metric_expression,
)
from knowledge_base.governance.schema_catalog import SchemaCatalog
from knowledge_base.hitl.schemas import (
    BusinessRuleInput,
    ClarificationAnswer,
    DerivedLogicInput,
    FlowStateInput,
    GlossaryDefinitionInput,
    KpiBindingInput,
    MandatoryFilterInput,
    MetricFormulaInput,
    RelationshipSemanticInput,
    RoleMappingInput,
)

logger = logging.getLogger(__name__)

_PROSE_HINT = re.compile(
    r"\b(from|where|join|with|then|per\s+order|filter|only\s+when)\b",
    re.IGNORECASE,
)

# Explicit "I don't know / you decide" style deferrals → needs_business_review when available
_DEFERRAL_RE = re.compile(
    r"""^\s*(
        idk|
        i\s*don'?t\s*know|
        dont\s*know|
        don'?t\s*know|
        no\s*idea|
        not\s*sure|
        unsure|
        skip(?:\s*this)?|
        n/?a|
        none|
        you\s*decide|
        u\s*decide|
        your\s*call|
        whatever\s*you\s*(think|decide|want)|
        up\s*to\s*you|
        dealer'?s?\s*choice|
        leave\s*it|
        pass|
        tbd|
        unknown|
        needs?\s*(owner\s*)?review|
        business\s*review|
        ask\s*(the\s*)?(owner|business|someone)
    )\s*[.!]?\s*$""",
    re.IGNORECASE | re.VERBOSE,
)


def is_explicit_deferral(text: str) -> bool:
    """True when the user is clearly deferring (idk / you decide / etc.)."""
    raw = str(text or "").strip()
    if not raw or len(raw) > 120:
        return False
    return bool(_DEFERRAL_RE.match(raw))


class AnswerNormalizationError(Exception):
    """Hard-fail when free-text cannot be mapped to a validator-safe payload."""

    def __init__(self, message: str, *, audit: Optional[Dict[str, Any]] = None):
        super().__init__(message)
        self.message = message
        self.audit = audit or {}


class NormalizedHitlAnswer(BaseModel):
    action: str = "provide"  # provide | select | reject | needs_review
    chosen_option_id: Optional[str] = None
    structured_value: Dict[str, Any] = Field(default_factory=dict)
    reason: str = ""
    confidence: float = 0.0
    summary: str = ""  # short human-readable "Interpreted as: …"


class NormalizeResult(BaseModel):
    """Outcome of normalize_user_answer_if_needed."""

    answer: ClarificationAnswer
    applied: bool = False
    skipped: bool = True
    summary: Optional[str] = None
    audit: Dict[str, Any] = Field(default_factory=dict)
    # When set, caller MUST raise BatchValidationError / ReviewValidationError (hard fail).
    error: Optional[str] = None


def _settings_enabled() -> bool:
    try:
        from config.settings import KB_HITL_LLM_ANSWER_NORMALIZE_ENABLED
        return bool(KB_HITL_LLM_ANSWER_NORMALIZE_ENABLED)
    except Exception:
        return True


def _timeout_seconds() -> float:
    try:
        from config.settings import KB_HITL_LLM_ANSWER_NORMALIZE_TIMEOUT_SECONDS
        return float(KB_HITL_LLM_ANSWER_NORMALIZE_TIMEOUT_SECONDS)
    except Exception:
        return 25.0


def catalog_column_snippet(
    catalog: SchemaCatalog,
    *,
    preferred_tables: Optional[Sequence[str]] = None,
    max_tables: int = 40,
    max_cols_per_table: int = 40,
) -> str:
    """Bounded catalog with datatypes so numbers/strings stay literals, not columns."""
    preferred = {str(t).strip().lower() for t in (preferred_tables or []) if t}
    ordered_keys = []
    for key, spec in catalog.tables.items():
        name = spec.name or key
        if name.lower() in preferred or key.lower() in preferred:
            ordered_keys.append((key, spec))
    for key, spec in catalog.tables.items():
        if (key, spec) not in ordered_keys:
            ordered_keys.append((key, spec))
    rows: List[str] = []
    for key, spec in ordered_keys[:max_tables]:
        cols = list(spec.columns.values())[:max_cols_per_table]
        # name(datatype) — datatype helps distinguish literals vs columns
        col_bits = [
            f"{c.name}({c.data_type or c.type_family or 'unknown'})"
            for c in cols
        ]
        rows.append(f"- {spec.name}: {', '.join(col_bits)}")
    return "\n".join(rows) if rows else "(no catalog tables)"


def extract_raw_user_text(answer: ClarificationAnswer, domain: str = "") -> str:
    """Pull the free-text intent from other_text or stringy structured fields."""
    if answer.other_text and str(answer.other_text).strip():
        return str(answer.other_text).strip()
    sv = answer.structured_value if isinstance(answer.structured_value, dict) else {}
    if not sv:
        return ""
    domain = (domain or "").lower()
    preferred_keys = {
        "metric": ("corrected_formula_sql", "formula_sql"),
        "derived_logic": ("expression_sql", "corrected_formula_sql"),
        "mandatory_filter": ("condition",),
        "business_rule": ("condition", "outcome"),
        "glossary": ("definition", "term"),
        "kpi": ("linked_metric_record_key", "target_value"),
        "relationship": ("right_table", "right_column", "left_table", "left_column"),
        "role_mapping": ("role",),
        "flow": ("process_name", "state", "triggering_condition"),
    }.get(domain, ())
    parts: List[str] = []
    for key in preferred_keys:
        val = sv.get(key)
        if isinstance(val, str) and val.strip():
            parts.append(val.strip())
    if parts:
        return " | ".join(parts)
    for val in sv.values():
        if isinstance(val, str) and val.strip():
            return val.strip()
    return ""


def _option_ids(options: Sequence[Any]) -> List[str]:
    ids: List[str] = []
    for opt in options or []:
        if isinstance(opt, dict):
            oid = opt.get("option_id")
        else:
            oid = getattr(opt, "option_id", None)
        if oid:
            ids.append(str(oid))
    return ids


def _needs_review_option_id(options: Sequence[Any]) -> Optional[str]:
    for oid in _option_ids(options):
        low = oid.lower()
        if low in {"needs_business_review", "needs_review", "__needs_review__"}:
            return oid
        if "needs_review" in low or "business_review" in low:
            return oid
    return None


def deferral_select_result(
    answer: ClarificationAnswer,
    *,
    options: Sequence[Any],
    raw_text: str = "",
    domain: str = "",
) -> Optional["NormalizeResult"]:
    """Map explicit deferral language to needs_business_review when that option exists."""
    raw = (raw_text or extract_raw_user_text(answer, domain) or "").strip()
    if not is_explicit_deferral(raw):
        return None
    oid = _needs_review_option_id(options)
    audit: Dict[str, Any] = {
        "raw_input": raw,
        "status": "deferred_explicit",
        "matched": "explicit_deferral_phrase",
        "domain": domain,
    }
    if not oid:
        return NormalizeResult(
            answer=answer,
            skipped=False,
            applied=False,
            audit=audit,
            error=(
                f"You deferred with '{raw}', but this question has no "
                "'needs_business_review' option. Pick an available option or provide a concrete answer."
            ),
        )
    answer.action = "select"
    answer.chosen_option_id = oid
    answer.structured_value = None
    answer.other_text = None
    summary = f"Interpreted as: defer to owner review ({oid})"
    return NormalizeResult(
        answer=answer,
        applied=True,
        skipped=False,
        summary=summary,
        audit={**audit, "chosen_option_id": oid, "summary": summary},
    )


def _metric_validation(formula: str, catalog: SchemaCatalog, target_table: Optional[str]):
    accepted = set(catalog.tables.keys())
    if target_table:
        accepted.add(target_table)
    return validate_metric_expression(
        formula or "",
        catalog=catalog,
        accepted_tables=accepted,
        target_table=target_table,
    )


def _metric_formula_ok(formula: str, catalog: SchemaCatalog, target_table: Optional[str]) -> bool:
    if not formula or not str(formula).strip():
        return False
    lowered = f" {formula.lower()} "
    if _PROSE_HINT.search(formula) and (" from " in lowered or " where " in lowered):
        return False
    val = _metric_validation(formula, catalog, target_table)
    return val.status in (
        ExpressionValidationStatus.VALID,
        ExpressionValidationStatus.VALID_WITH_WARNING,
    )


def _columns_for_tables(
    catalog: SchemaCatalog,
    preferred_tables: Sequence[str],
    *,
    type_families: Optional[Sequence[str]] = None,
    limit: int = 8,
) -> List[str]:
    preferred = [str(t).strip() for t in preferred_tables if t]
    families = {f.lower() for f in (type_families or [])}
    out: List[str] = []
    table_specs = []
    if preferred:
        for t in preferred:
            spec = catalog.get_table(t)
            if spec:
                table_specs.append(spec)
    if not table_specs:
        table_specs = list(catalog.tables.values())[:3]
    for spec in table_specs:
        for col in spec.columns.values():
            if families and str(col.type_family or "").lower() not in families:
                continue
            out.append(f"{spec.name}.{col.name}")
            if len(out) >= limit:
                return out
    return out


def looks_like_sql_formula(text: str) -> bool:
    """Heuristic: user typed SQL / formula rather than synonym terms."""
    raw = str(text or "").strip()
    if not raw:
        return False
    low = raw.lower()
    if re.search(r"\b(select|from|where|join|group\s+by|order\s+by)\b", low):
        return True
    if re.search(r"\b(sum|count|avg|min|max)\s*\(", low):
        return True
    if re.search(r"\bcase\s+when\b", low):
        return True
    if "." in raw and re.search(r"[a-z_][a-z0-9_]*\.[a-z_][a-z0-9_]*", low):
        return True
    return False


def metric_missing_field_from_finding(finding_code: Optional[str]) -> Optional[str]:
    code = str(finding_code or "").strip()
    if code.startswith("metric_") and code.endswith("_unresolved"):
        return code[len("metric_") : -len("_unresolved")]
    return None


# LLMs often invent near-synonym keys; map them onto MetricFormulaInput fields.
_METRIC_SV_ALIASES: Dict[str, str] = {
    "business_entity": "base_entity",
    "entity": "base_entity",
    "measured_entity": "base_entity",
    "grain": "entity_grain",
    "entity_granularity": "entity_grain",
    "dimensions": "valid_dimensions",
    "filters": "default_filters",
    "owner": "definition_owner",
}

_METRIC_SCALAR_FIELDS = frozenset({
    "aggregation", "base_entity", "entity_grain", "time_field", "time_basis",
    "currency", "unit", "null_handling", "duplicate_handling", "definition_owner",
    "metric_name",
})
_METRIC_LIST_FIELDS = frozenset({"synonyms", "valid_dimensions", "validation_cases"})


def canonicalize_metric_structured_value(sv: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    """Rewrite common LLM alias keys to MetricFormulaInput field names."""
    if not isinstance(sv, dict):
        return {}
    out: Dict[str, Any] = {}
    for key, val in sv.items():
        canon = _METRIC_SV_ALIASES.get(str(key), str(key))
        if canon in out and out[canon] not in (None, "", [], {}):
            continue
        out[canon] = val
    return out


def coerce_metric_field_from_misplaced_input(
    finding_code: Optional[str],
    structured_value: Optional[Dict[str, Any]] = None,
    *,
    raw_text: str = "",
) -> Optional[Dict[str, Any]]:
    """
    When a non-formula metric field question was answered with English stuffed into
    corrected_formula_sql / other_text, coerce to that field (not SQL).
    """
    missing = metric_missing_field_from_finding(finding_code)
    if not missing or missing in {"corrected_formula_sql", "formula_sql"}:
        return None
    sv = canonicalize_metric_structured_value(structured_value if isinstance(structured_value, dict) else {})
    if missing == "synonyms":
        return coerce_synonyms_from_misplaced_input(sv or {"corrected_formula_sql": raw_text})

    existing = sv.get(missing)
    if isinstance(existing, str) and existing.strip():
        return {missing: existing.strip()}
    if isinstance(existing, list) and any(str(x).strip() for x in existing):
        return {missing: existing}

    raw = (
        raw_text
        or str(sv.get("corrected_formula_sql") or sv.get("formula_sql") or "")
    ).strip()
    if not raw or is_explicit_deferral(raw) or looks_like_sql_formula(raw):
        return None

    if missing in _METRIC_LIST_FIELDS:
        parts = [p.strip() for p in re.split(r"[,;|/]+", raw) if p.strip()]
        return {missing: parts or [raw]}
    # Scalar business label — take first clause / sentence
    label = re.split(r"[.\n;|/]+", raw, maxsplit=1)[0].strip()
    label = re.sub(r"^(it\s+(is|measures)|the\s+entity\s+is|entity\s*[:=]\s*)", "", label, flags=re.I).strip()
    if not label or len(label) > 200:
        return None
    return {missing: label}


def graceful_metric_validation_error(
    *,
    question_id: str,
    finding_code: Optional[str] = None,
    question_text: str = "",
    formula: str = "",
    validation_errors: Optional[Sequence[str]] = None,
    catalog: Optional[SchemaCatalog] = None,
    preferred_tables: Optional[Sequence[str]] = None,
) -> str:
    """Human-readable Gate 2 metric error (no raw enum dumps)."""
    missing = metric_missing_field_from_finding(finding_code)
    errs = [str(e) for e in (validation_errors or []) if e]
    formula = str(formula or "").strip()

    if missing == "synonyms":
        return (
            f"Question '{question_id}' asks for synonyms (alternate business names"
            + (f" for “{_quote_metric_name(question_text)}”" if question_text else "")
            + "), not a SQL formula. "
            'Send structured_value like {"synonyms": ["term1", "term2"]} '
            "or choose needs_business_review."
            + (
                " Tip: metric formulas must be scalar expressions only "
                "(no FROM/WHERE/JOIN)."
                if formula and looks_like_sql_formula(formula)
                else ""
            )
        )

    if missing and missing != "corrected_formula_sql" and missing != "formula_sql":
        pretty = missing.replace("_", " ")
        return (
            f"Question '{question_id}' is waiting on '{pretty}', not only a formula rewrite. "
            f"Send structured_value with '{missing}' set"
            + (f" (question: {question_text[:120]})" if question_text else "")
            + ", or choose needs_business_review."
        )

    if catalog is not None:
        return actionable_metric_failure(
            formula or "(empty formula)",
            catalog=catalog,
            preferred_tables=preferred_tables,
            validation_errors=errs,
        )

    status_hint = "; ".join(errs[:3]) if errs else "invalid formula"
    return (
        f"Could not accept formula for question '{question_id}': {status_hint}. "
        "Use a scalar expression only (e.g. SUM(table.col), COUNT(*), "
        "SUM(CASE WHEN … THEN 1 ELSE 0 END)) — no FROM/WHERE/JOIN."
    )


def _quote_metric_name(question_text: str) -> str:
    m = re.search(r"[“\"]([^”\"]+)[”\"]", question_text or "")
    if m:
        return m.group(1)
    m = re.search(r"as\s+[“\"]?(.+?)[”\"]?\s*\??$", question_text or "", re.I)
    return (m.group(1).strip() if m else question_text[:80]).strip()


def coerce_synonyms_from_misplaced_input(structured_value: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """
    If a synonyms question was answered with free text stuffed into
    corrected_formula_sql / formula_sql, coerce to synonyms when it is NOT SQL.
    """
    if not isinstance(structured_value, dict):
        return None
    if structured_value.get("synonyms"):
        return None
    raw = structured_value.get("corrected_formula_sql") or structured_value.get("formula_sql")
    if not isinstance(raw, str) or not raw.strip():
        return None
    if is_explicit_deferral(raw):
        return None
    if looks_like_sql_formula(raw):
        return None
    parts = [p.strip() for p in re.split(r"[,;|/]+", raw) if p.strip()]
    if not parts:
        parts = [raw.strip()]
    return {"synonyms": parts}


def actionable_metric_failure(
    raw: str,
    *,
    catalog: SchemaCatalog,
    preferred_tables: Optional[Sequence[str]] = None,
    validation_errors: Optional[Sequence[str]] = None,
    llm_reason: str = "",
) -> str:
    """HTTP-facing hard-fail message with catalog hints."""
    preferred = list(preferred_tables or [])
    errs = [str(e) for e in (validation_errors or []) if e]
    unknown = next((e for e in errs if "Unknown table or column" in e), None)
    parse_fail = next((e for e in errs if "parse" in e.lower()), None)

    bits = [f"Could not map '{raw[:180]}' to a valid metric formula."]
    if llm_reason:
        bits.append(llm_reason[:200])
    if unknown:
        bits.append(unknown)
        # Suggest date-like columns when user mentioned date/signup
        if re.search(r"date|signup|created|updated|time", raw, re.I):
            dates = _columns_for_tables(
                catalog, preferred, type_families=("date", "datetime"), limit=6
            )
            if dates:
                bits.append("Valid date/time columns include: " + ", ".join(dates))
        else:
            sample = _columns_for_tables(catalog, preferred, limit=8)
            if sample:
                bits.append("Valid columns include: " + ", ".join(sample))
    elif parse_fail:
        bits.append(
            "Use a scalar expression only (e.g. SUM(table.col), COUNT(*), "
            "SUM(CASE WHEN … THEN 1 ELSE 0 END)) — no FROM/WHERE/JOIN."
        )
    elif errs:
        bits.append("; ".join(errs[:3]))
    else:
        bits.append(
            "Provide a catalog-qualified scalar formula, or choose an explicit option."
        )
    return " ".join(bits)


def answer_needs_normalization(
    answer: ClarificationAnswer,
    *,
    domain: str,
    catalog: Optional[SchemaCatalog] = None,
    target_table: Optional[str] = None,
    finding_code: Optional[str] = None,
) -> bool:
    """True when free text / invalid structured payload should go through the LLM."""
    action = (answer.action or "").lower()
    domain = (domain or "").lower()

    if action in {"reject", "confirm_all", "reject_all", "flag_wrong", "accept_recommendation"}:
        return False
    if action == "select" and answer.chosen_option_id and not answer.other_text:
        return False

    if action == "other" and (answer.other_text or "").strip():
        return True

    raw = extract_raw_user_text(answer, domain)
    if not raw:
        return False

    if is_explicit_deferral(raw):
        return True

    if domain == "metric":
        sv = canonicalize_metric_structured_value(
            answer.structured_value if isinstance(answer.structured_value, dict) else {}
        )
        missing = metric_missing_field_from_finding(finding_code)
        syn = sv.get("synonyms") if sv else None
        if (
            missing == "synonyms"
            and isinstance(syn, list)
            and any(str(x).strip() for x in syn)
            and not sv.get("corrected_formula_sql")
            and not sv.get("formula_sql")
        ):
            return False
        # Metadata-field questions (base_entity, entity_grain, …): skip when already set
        if missing and missing not in {"corrected_formula_sql", "formula_sql", "synonyms"}:
            field_val = sv.get(missing)
            has_field = (
                (isinstance(field_val, str) and field_val.strip())
                or (isinstance(field_val, list) and any(str(x).strip() for x in field_val))
                or (isinstance(field_val, dict) and bool(field_val))
            )
            formula_only = str(sv.get("corrected_formula_sql") or sv.get("formula_sql") or "").strip()
            if has_field and not formula_only:
                return False
        formula = ""
        if sv:
            formula = str(sv.get("corrected_formula_sql") or sv.get("formula_sql") or "")
        if not formula and action == "other":
            formula = raw
        text_val = formula or raw
        if not catalog:
            return True
        # English / prose for a non-formula finding still needs understanding,
        # but metadata findings are handled by field-aware LLM / coerce — not as SQL.
        if text_val and not looks_like_sql_formula(text_val):
            return True
        return not _metric_formula_ok(text_val, catalog, target_table)

    if domain == "relationship":
        sv = answer.structured_value if isinstance(answer.structured_value, dict) else {}
        try:
            RelationshipSemanticInput.model_validate(sv)
            if catalog and not (
                catalog.has_endpoint(sv.get("left_table", ""), sv.get("left_column", ""))
                and catalog.has_endpoint(sv.get("right_table", ""), sv.get("right_column", ""))
            ):
                return True
            return False
        except Exception:
            return True

    model_map = {
        "kpi": KpiBindingInput,
        "glossary": GlossaryDefinitionInput,
        "business_rule": BusinessRuleInput,
        "mandatory_filter": MandatoryFilterInput,
        "derived_logic": DerivedLogicInput,
        "role_mapping": RoleMappingInput,
        "flow": FlowStateInput,
    }
    model_cls = model_map.get(domain)
    if model_cls and isinstance(answer.structured_value, dict):
        try:
            model_cls.model_validate(answer.structured_value)
            if domain == "derived_logic":
                expr = str(answer.structured_value.get("expression_sql") or "")
                return bool(_PROSE_HINT.search(expr) and (
                    " from " in f" {expr.lower()} " or " where " in f" {expr.lower()} "
                ))
            if domain == "mandatory_filter":
                cond = str(answer.structured_value.get("condition") or "")
                return bool(_PROSE_HINT.search(cond) and (
                    " from " in f" {cond.lower()} " or "filter" in cond.lower()
                ))
            return False
        except Exception:
            return True

    if action == "other":
        return True
    if action == "provide" and not answer.structured_value:
        return bool(raw)
    return bool(raw and action in {"provide", "other"})


def _domain_output_hint(domain: str, *, finding_code: str = "") -> str:
    missing = metric_missing_field_from_finding(finding_code)
    if domain == "metric" and missing == "synonyms":
        return (
            "This question asks for SYNONYMS (alternate business names), not SQL. "
            "If the user wrote an English definition or description, EXTRACT short synonym phrases "
            'into structured_value.synonyms (e.g. "Number of review records." → '
            '["review count", "number of reviews", "review records"]). '
            "Do NOT put English into corrected_formula_sql. "
            "If user says idk/you decide → action=select needs_business_review. "
            "Set summary like 'Interpreted as synonyms: …'."
        )
    if domain == "metric" and missing and missing not in {"corrected_formula_sql", "formula_sql"}:
        pretty = missing.replace("_", " ")
        return (
            f"This question asks for the metric field '{missing}' ({pretty}), NOT a SQL formula. "
            f'Put the answer ONLY in structured_value.{missing} '
            f'(use exactly the key "{missing}" — never aliases like business_entity/entity). '
            "Do NOT put English into corrected_formula_sql. "
            "If user says idk/you decide → action=select needs_business_review. "
            f"Set summary like 'Interpreted as {pretty}: …'."
        )
    hints = {
        "metric": (
            "If the user wrote an English definition of a metric, TRANSLATE it into a scalar "
            "SQL formula using only catalog columns "
            '(structured_value.corrected_formula_sql, null_handling="skip_nulls"). '
            "No FROM/WHERE/JOIN — use CASE WHEN for filters. "
            "If the question is about synonyms, return synonyms list instead. "
            "If the question is about base_entity / entity_grain / other metadata, "
            "return that field name exactly (not business_entity). "
            "If user says idk/you decide/not sure → action=select needs_business_review. "
            "Set summary to a short 'Interpreted as: …' string."
        ),
        "relationship": (
            'Return structured_value like '
            '{"left_table":"...","left_column":"...","right_table":"...","right_column":"..."}. '
            "Or action=select with an option_id from the list. "
            "If user says idk/you decide → needs_business_review. Set summary."
        ),
        "glossary": (
            "From English text, extract term+definition+synonyms. "
            "idk/you decide → needs_business_review. Set summary."
        ),
        "business_rule": (
            "From English text, extract condition/outcome. "
            "idk/you decide → needs_business_review. Set summary."
        ),
        "kpi": 'Return {"linked_metric_record_key":"...","target_value":null,"unit":null,"period":null}; set summary.',
        "mandatory_filter": 'Return {"condition":"<SQL predicate>","target_table":"...","scope":null}; set summary.',
        "derived_logic": 'Return {"expression_sql":"<scalar expression>","referenced_keys":[],"target_table":null}; set summary.',
        "role_mapping": 'Return {"role":"...","affected_tables":[],"affected_rule_keys":[]}; set summary.',
        "flow": 'Return {"process_name":"...","state":"...","transition":null,"triggering_condition":null}; set summary.',
    }
    return hints.get(domain, "Return the best structured_value object for this domain; set summary.")


async def _call_lite_normalize(
    *,
    domain: str,
    raw_text: str,
    question_text: str,
    options: Sequence[Any],
    catalog: SchemaCatalog,
    current_value: Optional[str] = None,
    preferred_tables: Optional[Sequence[str]] = None,
    finding_code: str = "",
) -> Optional[NormalizedHitlAnswer]:
    option_ids = _option_ids(options)
    snippet = catalog_column_snippet(catalog, preferred_tables=preferred_tables)
    system = (
        "You are the smart understanding layer for a governed analytics KB HITL gate.\n"
        "Users do NOT need to answer in exact schema form. They may write English definitions, "
        "messy SQL, idk/you decide, or partial thoughts. Understand intent and emit the exact "
        "structured payload the validators accept.\n"
        "Never invent tables or columns not listed in the catalog.\n"
        "\n"
        "Decision rules (apply in order):\n"
        "1) EXPLICIT DEFERRAL — idk, I don't know, not sure, no idea, skip, n/a, none, "
        "you decide, u decide, your call, up to you, whatever you think, pass, tbd, unknown, "
        "needs review, ask the owner/business → action=select with chosen_option_id = "
        "needs_business_review / needs_review / __needs_review__ from Allowed option_ids. "
        "summary: 'Interpreted as: defer to owner review'.\n"
        "2) ENGLISH DEFINITION / FREE TEXT — extract what the question needs:\n"
        "   - synonym questions: short synonym phrases in structured_value.synonyms\n"
        "   - base_entity / entity_grain / currency / unit / other metadata findings: "
        "put the value in that EXACT field name (never invent aliases)\n"
        "   - formula/metric questions: scalar SQL in corrected_formula_sql "
        "(no FROM/WHERE/JOIN; CASE WHEN for filters; only catalog columns)\n"
        "   - glossary/business_rule/etc.: fill that domain's fields from the prose\n"
        "3) OPTION MATCH — action=select with an allowed option_id when they clearly pick one.\n"
        "4) UNSAFE — if you cannot map without inventing schema, action=needs_review with reason.\n"
    )
    user = "\n".join([
        f"Domain: {domain}",
        f"Finding code: {finding_code or '(none)'}",
        f"Question: {question_text or '(none)'}",
        f"User input: {raw_text}",
        f"Current value: {current_value or '(none)'}",
        f"Allowed option_ids: {option_ids or []}",
        f"Catalog columns (name(datatype)):\n{snippet}",
        _domain_output_hint(domain, finding_code=finding_code),
        "Return JSON fields: action, chosen_option_id, structured_value, reason, confidence, summary.",
    ])

    try:
        from knowledge_base.utils.llm_provider import get_llm_lite
        llm = get_llm_lite().with_structured_output(NormalizedHitlAnswer, method="function_calling")
        result = await asyncio.wait_for(
            llm.ainvoke([
                {"role": "system", "content": system},
                {"role": "user", "content": user},
            ]),
            timeout=_timeout_seconds(),
        )
        if isinstance(result, NormalizedHitlAnswer):
            return result
        if isinstance(result, dict):
            return NormalizedHitlAnswer.model_validate(result)
    except Exception:
        logger.warning("[answer_normalizer] lite LLM normalize failed domain=%s", domain, exc_info=True)
    return None


def _summary_for(safe: NormalizedHitlAnswer, domain: str) -> str:
    if safe.summary and safe.summary.strip():
        return safe.summary.strip()
    sv = safe.structured_value or {}
    if domain == "metric" and sv.get("corrected_formula_sql"):
        return f"Interpreted as: {sv['corrected_formula_sql']}"
    if domain == "relationship":
        return (
            "Interpreted as: "
            f"{sv.get('left_table')}.{sv.get('left_column')} → "
            f"{sv.get('right_table')}.{sv.get('right_column')}"
        )
    if domain == "glossary" and sv.get("term"):
        return f"Interpreted as: {sv.get('term')} — {sv.get('definition', '')}"[:200]
    return (safe.reason or "Normalized user input").strip()


def _post_validate_normalized(
    domain: str,
    normalized: NormalizedHitlAnswer,
    *,
    catalog: SchemaCatalog,
    options: Sequence[Any],
    target_table: Optional[str] = None,
    allow_deferral_select: bool = False,
) -> tuple[Optional[NormalizedHitlAnswer], Optional[List[str]], Optional[str]]:
    """
    Returns (safe_payload | None, validation_errors | None, hard_fail_reason | None).

    needs_review / unmappable → hard_fail_reason, except when allow_deferral_select
    and the chosen option is an explicit needs_business_review soft-exit.
    """
    action = (normalized.action or "").lower()
    domain = (domain or "").lower()

    if action == "needs_review":
        if allow_deferral_select:
            oid = _needs_review_option_id(options)
            if oid:
                return (
                    NormalizedHitlAnswer(
                        action="select",
                        chosen_option_id=oid,
                        reason=normalized.reason or "User deferred",
                        confidence=normalized.confidence,
                        summary=normalized.summary or f"Interpreted as: defer to owner review ({oid})",
                    ),
                    None,
                    None,
                )
        return None, None, (normalized.reason or "Could not safely map this answer to schema.").strip()

    if action == "select":
        oid = normalized.chosen_option_id
        if oid and oid in _option_ids(options):
            low = oid.lower()
            is_review = "needs_review" in low or "business_review" in low
            if is_review and not allow_deferral_select:
                return None, None, (
                    normalized.reason
                    or "Answer is too ambiguous to apply automatically. "
                    "Please refine the answer or explicitly choose Needs owner review."
                )
            return normalized, None, None
        action = "provide"

    if action == "reject":
        return NormalizedHitlAnswer(action="reject", reason=normalized.reason, summary=normalized.summary), None, None

    sv = canonicalize_metric_structured_value(normalized.structured_value or {}) if domain == "metric" else (normalized.structured_value or {})
    try:
        if domain == "metric":
            model = MetricFormulaInput.model_validate(sv)
            formula = (model.corrected_formula_sql or "").strip()
            # Synonyms / metadata-only patches: do not require a formula rewrite
            if formula:
                val = _metric_validation(formula, catalog, target_table)
                if val.status not in (
                    ExpressionValidationStatus.VALID,
                    ExpressionValidationStatus.VALID_WITH_WARNING,
                ):
                    return None, list(val.errors or []), None
            elif not (
                model.synonyms
                or model.metric_name
                or model.aggregation
                or model.null_handling
                or model.base_entity
                or model.entity_grain
                or model.time_field
                or model.time_basis
                or model.currency
                or model.unit
                or model.duplicate_handling
                or model.definition_owner
                or model.valid_dimensions
                or model.default_filters
                or model.exclusions
                or model.validation_cases
            ):
                # Must have at least something useful beyond empty formula
                if not model.model_fields_set:
                    return None, ["Empty metric patch"], None
            return (
                NormalizedHitlAnswer(
                    action="provide",
                    structured_value=model.model_dump(exclude_none=True),
                    reason=normalized.reason,
                    confidence=normalized.confidence,
                    summary=normalized.summary,
                ),
                None,
                None,
            )
        if domain == "relationship":
            model = RelationshipSemanticInput.model_validate(sv)
            if not (
                catalog.has_endpoint(model.left_table, model.left_column)
                and catalog.has_endpoint(model.right_table, model.right_column)
            ):
                return None, [
                    f"Unknown endpoints {model.left_table}.{model.left_column} / "
                    f"{model.right_table}.{model.right_column}"
                ], None
            return (
                NormalizedHitlAnswer(
                    action="provide",
                    structured_value=model.model_dump(exclude_none=True),
                    reason=normalized.reason,
                    confidence=normalized.confidence,
                    summary=normalized.summary,
                ),
                None,
                None,
            )
        model_map = {
            "kpi": KpiBindingInput,
            "glossary": GlossaryDefinitionInput,
            "business_rule": BusinessRuleInput,
            "mandatory_filter": MandatoryFilterInput,
            "derived_logic": DerivedLogicInput,
            "role_mapping": RoleMappingInput,
            "flow": FlowStateInput,
        }
        cls = model_map.get(domain)
        if not cls:
            return None, [f"Unsupported domain '{domain}'"], None
        model = cls.model_validate(sv)
        # derived_logic: accept model-valid payloads; expression catalog check is metric-only
        return (
            NormalizedHitlAnswer(
                action="provide",
                structured_value=model.model_dump(exclude_none=True),
                reason=normalized.reason,
                confidence=normalized.confidence,
                summary=normalized.summary,
            ),
            None,
            None,
        )
    except Exception as exc:
        logger.debug("[answer_normalizer] post-validate failed domain=%s", domain, exc_info=True)
        return None, [str(exc)], None


async def normalize_user_answer_if_needed(
    answer: ClarificationAnswer,
    *,
    domain: str,
    catalog: SchemaCatalog,
    question_text: str = "",
    options: Optional[Sequence[Any]] = None,
    current_value: Optional[str] = None,
    target_table: Optional[str] = None,
    preferred_tables: Optional[Sequence[str]] = None,
    finding_code: str = "",
) -> NormalizeResult:
    """
    Rewrite answer when free text needs governance-safe structure.

    Product rule: users may write English / idk / messy SQL — lite LLM understands
    intent. Deterministic deferral/synonym coerce are fallbacks only.

    If normalization was required but could not produce a valid payload, ``error``
    is set — callers must hard-fail (do not silently accept the raw input).
    """
    options = options or []
    base_audit: Dict[str, Any] = {
        "domain": domain,
        "finding_code": finding_code,
        "raw_input": extract_raw_user_text(answer, domain),
        "enabled": _settings_enabled(),
    }

    if not _settings_enabled():
        return NormalizeResult(answer=answer, skipped=True, audit={**base_audit, "status": "disabled"})

    if not answer_needs_normalization(
        answer,
        domain=domain,
        catalog=catalog,
        target_table=target_table,
        finding_code=finding_code,
    ):
        return NormalizeResult(
            answer=answer,
            skipped=True,
            audit={**base_audit, "status": "skipped_already_valid"},
        )

    raw = extract_raw_user_text(answer, domain)
    if not raw:
        return NormalizeResult(answer=answer, skipped=True, audit={**base_audit, "status": "skipped_empty"})

    preferred = list(preferred_tables or [])
    if target_table and target_table not in preferred:
        preferred.insert(0, target_table)

    # Primary path: lite LLM understands English / idk / messy SQL
    llm_out = await _call_lite_normalize(
        domain=domain,
        raw_text=raw,
        question_text=question_text,
        options=options,
        catalog=catalog,
        current_value=current_value,
        preferred_tables=preferred,
        finding_code=finding_code,
    )

    if not llm_out:
        # Fallbacks when LLM unavailable
        deferred = deferral_select_result(answer, options=options, raw_text=raw, domain=domain)
        if deferred is not None:
            deferred.audit = {**base_audit, **deferred.audit, "fallback": "deterministic_deferral"}
            return deferred
        missing = metric_missing_field_from_finding(finding_code)
        if missing == "synonyms":
            coerced = coerce_synonyms_from_misplaced_input(
                answer.structured_value if isinstance(answer.structured_value, dict) else {"corrected_formula_sql": raw}
            )
            if coerced:
                answer.action = "provide"
                answer.structured_value = coerced
                answer.other_text = None
                return NormalizeResult(
                    answer=answer,
                    applied=True,
                    skipped=False,
                    summary=f"Interpreted as synonyms: {coerced.get('synonyms')}",
                    audit={**base_audit, "status": "ok", "fallback": "coerce_synonyms"},
                )
        if missing and missing not in {"corrected_formula_sql", "formula_sql"}:
            coerced = coerce_metric_field_from_misplaced_input(
                finding_code,
                answer.structured_value if isinstance(answer.structured_value, dict) else None,
                raw_text=raw,
            )
            if coerced:
                answer.action = "provide"
                answer.structured_value = coerced
                answer.other_text = None
                pretty = missing.replace("_", " ")
                return NormalizeResult(
                    answer=answer,
                    applied=True,
                    skipped=False,
                    summary=f"Interpreted as {pretty}: {coerced.get(missing)}",
                    audit={**base_audit, "status": "ok", "fallback": f"coerce_{missing}"},
                )
        err = (
            graceful_metric_validation_error(
                question_id=getattr(answer, "question_id", "") or "",
                finding_code=finding_code,
                question_text=question_text,
                formula=raw if looks_like_sql_formula(raw) else "",
                catalog=catalog if domain == "metric" else None,
                preferred_tables=preferred,
            )
            if domain == "metric"
            else (
                f"Could not map '{raw[:180]}' to a valid {domain} answer. "
                "Please refine your input using catalog names, or choose an explicit option."
            )
        )
        if domain == "metric" and not metric_missing_field_from_finding(finding_code):
            err = actionable_metric_failure(raw, catalog=catalog, preferred_tables=preferred)
        return NormalizeResult(
            answer=answer,
            skipped=False,
            applied=False,
            audit={**base_audit, "status": "llm_failed"},
            error=err,
        )

    # If the LLM itself classified deferral language, allow selecting needs_review
    allow_deferral = is_explicit_deferral(raw) or is_explicit_deferral(llm_out.reason or "")
    if (llm_out.action or "").lower() in {"needs_review", "select"} and _needs_review_option_id(options):
        chosen = (llm_out.chosen_option_id or "").lower()
        if "needs_review" in chosen or "business_review" in chosen:
            allow_deferral = True

    safe, val_errors, hard_reason = _post_validate_normalized(
        domain,
        llm_out,
        catalog=catalog,
        options=options,
        target_table=target_table,
        allow_deferral_select=allow_deferral,
    )

    if hard_reason:
        coerced = coerce_metric_field_from_misplaced_input(
            finding_code,
            answer.structured_value if isinstance(answer.structured_value, dict) else None,
            raw_text=raw,
        ) if domain == "metric" else None
        if coerced:
            answer.action = "provide"
            answer.structured_value = coerced
            answer.other_text = None
            missing = metric_missing_field_from_finding(finding_code) or "field"
            pretty = missing.replace("_", " ")
            return NormalizeResult(
                answer=answer,
                applied=True,
                skipped=False,
                summary=f"Interpreted as {pretty}: {coerced.get(missing)}",
                audit={**base_audit, "status": "ok", "fallback": f"coerce_{missing}_after_llm"},
            )
        err = (
            graceful_metric_validation_error(
                question_id=getattr(answer, "question_id", "") or "",
                finding_code=finding_code,
                question_text=question_text,
                formula=raw if looks_like_sql_formula(raw) else "",
                catalog=catalog,
                preferred_tables=preferred,
            )
            if domain == "metric" and metric_missing_field_from_finding(finding_code)
            else (
                actionable_metric_failure(
                    raw,
                    catalog=catalog,
                    preferred_tables=preferred,
                    llm_reason=hard_reason,
                )
                if domain == "metric"
                else f"Could not map '{raw[:180]}' to a valid {domain} answer. {hard_reason}"
            )
        )
        return NormalizeResult(
            answer=answer,
            skipped=False,
            applied=False,
            audit={
                **base_audit,
                "status": "ambiguous",
                "llm_reason": hard_reason,
                "llm_action": llm_out.action,
            },
            error=err,
        )

    if not safe:
        # LLM may have used alias keys or formula when a metadata field was needed
        if domain == "metric":
            remapped = canonicalize_metric_structured_value(llm_out.structured_value or {})
            if remapped != (llm_out.structured_value or {}):
                retry = NormalizedHitlAnswer(
                    action=llm_out.action,
                    chosen_option_id=llm_out.chosen_option_id,
                    structured_value=remapped,
                    reason=llm_out.reason,
                    confidence=llm_out.confidence,
                    summary=llm_out.summary,
                )
                safe2, val_errors2, hard2 = _post_validate_normalized(
                    domain,
                    retry,
                    catalog=catalog,
                    options=options,
                    target_table=target_table,
                    allow_deferral_select=allow_deferral,
                )
                if safe2 and not hard2:
                    safe = safe2
                    val_errors = None
                    hard_reason = None
            if not safe:
                coerced = coerce_metric_field_from_misplaced_input(
                    finding_code,
                    remapped or (answer.structured_value if isinstance(answer.structured_value, dict) else None),
                    raw_text=raw,
                )
                if coerced:
                    answer.action = "provide"
                    answer.structured_value = coerced
                    answer.other_text = None
                    missing = metric_missing_field_from_finding(finding_code) or "field"
                    pretty = missing.replace("_", " ")
                    return NormalizeResult(
                        answer=answer,
                        applied=True,
                        skipped=False,
                        summary=f"Interpreted as {pretty}: {coerced.get(missing)}",
                        audit={
                            **base_audit,
                            "status": "ok",
                            "fallback": f"coerce_{missing}_after_validation",
                            "validation_errors": list(val_errors or []),
                        },
                    )
        if not safe:
            err = (
                graceful_metric_validation_error(
                    question_id=getattr(answer, "question_id", "") or "",
                    finding_code=finding_code,
                    question_text=question_text,
                    formula=raw if looks_like_sql_formula(raw) else "",
                    validation_errors=val_errors,
                    catalog=catalog,
                    preferred_tables=preferred,
                )
                if domain == "metric" and metric_missing_field_from_finding(finding_code)
                else (
                    actionable_metric_failure(
                        raw,
                        catalog=catalog,
                        preferred_tables=preferred,
                        validation_errors=val_errors,
                        llm_reason=llm_out.reason or "",
                    )
                    if domain in {"metric", "derived_logic"}
                    else (
                        f"Could not map '{raw[:180]}' to a valid {domain} answer. "
                        + ("; ".join(val_errors or []) or "Validation failed after normalization.")
                    )
                )
            )
            return NormalizeResult(
                answer=answer,
                skipped=False,
                applied=False,
                audit={
                    **base_audit,
                    "status": "validation_failed",
                    "normalized_payload": llm_out.structured_value,
                    "validation_errors": list(val_errors or []),
                },
                error=err,
            )

    summary = _summary_for(safe, domain)
    if safe.action == "select" and safe.chosen_option_id:
        answer.action = "select"
        answer.chosen_option_id = safe.chosen_option_id
        answer.structured_value = None
        answer.other_text = None
    elif safe.action == "reject":
        answer.action = "reject"
        answer.structured_value = None
        answer.other_text = None
    else:
        answer.action = "provide"
        answer.structured_value = safe.structured_value
        answer.other_text = None
        answer.chosen_option_id = None

    audit = {
        **base_audit,
        "status": "ok",
        "normalized_payload": safe.structured_value or {"chosen_option_id": safe.chosen_option_id},
        "validation_status": "valid",
        "summary": summary,
        "confidence": safe.confidence,
        "reason": safe.reason,
    }
    logger.info(
        "[answer_normalizer] normalized domain=%s summary=%s",
        domain,
        summary[:120],
    )
    return NormalizeResult(
        answer=answer,
        applied=True,
        skipped=False,
        summary=summary,
        audit=audit,
    )


async def normalize_review_patch_if_needed(
    patch: Dict[str, Any],
    *,
    record_kind: str,
    rule_type: Optional[str],
    catalog: SchemaCatalog,
    question_text: str = "",
    target_table: Optional[str] = None,
) -> Dict[str, Any]:
    """Normalize free-text fields inside a final-review edit patch. Raises on hard fail."""
    if record_kind == "entity":
        return patch

    domain = "relationship" if record_kind == "relationship" else (rule_type or "metric")
    formula = patch.get("corrected_formula_sql") or patch.get("formula_sql") or patch.get("expression_sql")
    free = patch.get("free_text") or patch.get("other_text") or patch.get("note")

    fake = ClarificationAnswer(
        question_id="review_edit",
        action="provide",
        structured_value=dict(patch),
        other_text=str(free).strip() if free else None,
    )
    use_domain = "metric" if domain in {"metric", "formula"} else domain
    if record_kind == "relationship":
        use_domain = "relationship"

    if not answer_needs_normalization(
        fake, domain=use_domain, catalog=catalog, target_table=target_table
    ):
        return patch

    result = await normalize_user_answer_if_needed(
        fake,
        domain=use_domain,
        catalog=catalog,
        question_text=question_text or f"Final review edit ({record_kind})",
        options=[],
        current_value=str(formula or ""),
        target_table=target_table,
    )
    if result.error:
        raise AnswerNormalizationError(result.error, audit=result.audit)

    if result.applied and isinstance(result.answer.structured_value, dict):
        merged = dict(patch)
        merged.update(result.answer.structured_value)
        if "corrected_formula_sql" in merged and "formula_sql" not in merged:
            merged["formula_sql"] = merged["corrected_formula_sql"]
        merged.pop("free_text", None)
        merged.pop("other_text", None)
        merged.pop("note", None)
        # Do not leak UX-only fields into review edit allowlists
        merged.pop("normalized_summary", None)
        return merged
    return patch
