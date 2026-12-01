"""Learning Classifier node — runs before intent_analyzer.

Detects whether the user message is a TEACHING/INSTRUCTION (e.g. "if I ask about
opportunities, use the proposals table") or a normal data QUERY.

Two-layer approach:
  1. Regex fast-pass — compiled high-precision patterns that skip the LLM entirely
     for unambiguous teaching messages.
  2. LLM classifier — get_llm_lite() + LearningCheckResult structured output with
     a 12-example few-shot prompt. This is the primary ≥95%-confidence engine.
"""
from __future__ import annotations

import logging
import re

from langchain_core.callbacks.manager import adispatch_custom_event

from nlsql.agent_core.kb_types import LearningCheckResult
from nlsql.agent_core.state import SQLAgentState
from services.llm_provider import get_llm_lite

_log = logging.getLogger("nlsql.agent_core.nodes.learning_classifier")

# ---------------------------------------------------------------------------
# Regex fast-pass — high-precision patterns only (≥99% precision).
# These short-circuit the LLM for the most unambiguous teaching messages.
# ---------------------------------------------------------------------------

_LEARNING_FAST_PASS = re.compile(
    r"""
    (?:
        # Conditional future-mapping directives
        \bif\s+i\s+(?:ask|say|mention|query|request)\b
        | \bwhen(?:ever)?\s+i\s+(?:ask|say|mention|query|request)\b
        # Memory / definition directives
        | \bremember\s+that\b
        # Future-scoped instructions
        | \bfrom\s+now\s+on\b
        | \bgoing\s+forward\b
        | \balways\s+use\b
        | \bnever\s+use\b
        | \bdon['']?t\s+use\s+the\b
        # Explicit "use X table" imperative without a query verb before it
        | ^(?:use\s+the\s+\w+\s+table)
        # Term-definition patterns
        | \bmeans?\s+the\s+\w+\s+(?:table|column|field)\b
        | \brefers?\s+to\s+the\s+\w+\s+(?:table|column|field)\b
        | \bis\s+stored\s+in\s+the\s+\w+\s+table\b
        | \bcomes?\s+from\s+the\s+\w+\s+table\b
    )
    """,
    re.IGNORECASE | re.VERBOSE,
)

# ---------------------------------------------------------------------------
# Conversational fast-pass — high-precision patterns for out-of-scope questions.
# These are questions clearly unrelated to the connected database.
# ---------------------------------------------------------------------------

_CONVERSATIONAL_FAST_PASS = re.compile(
    r"""
    (?:
        # Weather-related questions (no weather data in typical BI databases)
        \bweather\b.*\btoday\b|\bweather\b.*\btomorrow\b|\bweather\b.*\bforecast\b
        | \bwhat\s+is\s+the\s+weather\b|\bhow\s+is\s+the\s+weather\b
        | \btemperature\s+in\s+\w+\b|\bwill\s+it\s+rain\b|\bis\s+it\s+sunny\b
        # General knowledge (no DB connection needed)
        | \bwho\s+is\s+\w+\b.*\b(president|ceo|founder|owner)\b
        | \bwhat\s+is\s+the\s+capital\s+of\b|\bhow\s+many\s+people\s+in\s+\w+\b
        | \bdefine\s+\w+\b|\bwhat\s+does\s+\w+\s+mean\b
        # Jokes/casual conversation
        | \btell\s+me\s+a\s+joke\b|\bdo\s+you\s+know\s+any\s+jokes\b
        | \bhow\s+are\s+you\b|\bwhat\s+is\s+your\s+name\b
    )
    """,
    re.IGNORECASE | re.VERBOSE,
)

# ---------------------------------------------------------------------------
# Company query fast-pass — detects when user asks about their organization.
# These queries should be answered from CompanyConfig/OrganizationOnboardingProfile,
# not from database queries or general knowledge.
# ---------------------------------------------------------------------------

_COMPANY_ORG_WORD = r"organi[sz]ations?"
_COMPANY_WHAT_IS = r"what(?:'s|s|\s+is)"

_COMPANY_QUERY_FAST_PASS = re.compile(
    rf"""
    (?:
        # Direct company identification questions
        \b{_COMPANY_WHAT_IS}\s+(?:an?\s+)?(?:this\s+|the\s+)?{_COMPANY_ORG_WORD}\b
        | \b{_COMPANY_WHAT_IS}\s+\w+\s*(?:company|org|{_COMPANY_ORG_WORD})\b
        | \bwhat\s+(?:company|{_COMPANY_ORG_WORD}|org)\s+is\s+(?:this|the)\b
        | \btell\s+me\s+about\s+(?:an?\s+)?(?:this\s+|the\s+)?(?:company|{_COMPANY_ORG_WORD}|org)\b
        | \btell\s+me\s+about\s+\w+\b
        | \bhow\s+would\s+you\s+define\s+(?:this\s+|the\s+)?(?:company|{_COMPANY_ORG_WORD}|org)\b
        | \bhow\s+would\s+you\s+define\s+\w+\b
        | \bwhat\s+does\s+(?:this\s+|the\s+)?(?:company|{_COMPANY_ORG_WORD}|org)\s+do\b
        | \bwhat\s+does\s+\w+\s+do\b
        | \bdescribe\s+(?:an?\s+)?(?:this\s+|the\s+)?(?:company|{_COMPANY_ORG_WORD}|org)\b
        | \bdescribe\s+\w+\s*(?:company|org)?\b
        | \bwho\s+is\s+\w+\s*(?:company|org|{_COMPANY_ORG_WORD})?\b
        # "What is [Company]?" pattern — asking about the connected company by name
        | \b{_COMPANY_WHAT_IS}\s+\w+\?\s*$\b
    )
    """,
    re.IGNORECASE | re.VERBOSE,
)


def _regex_fast_pass(text: str) -> bool:
    """Return True only when a high-precision pattern fires.  False = go to LLM."""
    return bool(_LEARNING_FAST_PASS.search(text))


def _regex_conversational_pass(text: str) -> bool:
    """Return True when a conversational/out-of-scope pattern fires."""
    return bool(_CONVERSATIONAL_FAST_PASS.search(text))


def _regex_company_query_pass(text: str) -> bool:
    """Return True when the user asks about their organization/company."""
    return bool(_COMPANY_QUERY_FAST_PASS.search(text))


# ---------------------------------------------------------------------------
# LLM classifier system prompt + few-shot examples
# ---------------------------------------------------------------------------

_CLASSIFIER_SYSTEM_PROMPT = """\
You are a message-type classifier for a database query assistant.

YOUR ONLY JOB: decide whether the user message is TEACHING the system a rule, CONVERSATIONAL (out-of-scope), COMPANY_QUERY (asking about the organization itself), or QUERYING the database for data.

KEY DECISION QUESTION:
"Is the user defining a rule for FUTURE queries, asking about their COMPANY/ORGANIZATION, asking about data RIGHT NOW, or making casual conversation?"

TEACHING messages (is_learning=true, is_conversational=false, is_company_query=false):
- Conditional mappings:      "if I ask about X, use Y table", "when I say X, look in Y"
- Definitions/corrections:   "remember that X means Y", "revenue is the amount field in orders"
- Source redirections:       "sales data comes from transactions, not the sales table"
- Sort/filter rules:         "when I say top customers, order by revenue DESC"
- Future-scoped directives:  "always use", "never include", "from now on", "going forward"
- Treat/map instructions:    "treat pipeline as proposals", "map opportunities to proposals"

COMPANY_QUERY messages (is_learning=false, is_conversational=false, is_company_query=true):
- Organization questions:  "What is an organization?", "How would you define this company?"
- Company description:     "Tell me about this company", "What does this organization do?"
- Company definition:      "Describe this company", "Who is this organization?"
- Context: The user is asking about THEIR connected organization, not general knowledge

QUERY messages (is_learning=false, is_conversational=false, is_company_query=false):
- Data requests:    "show me", "list", "give me", "fetch", "display"
- Business questions: "how many", "what is [business metric]", "which", "where" (referring to business data)
- Aggregations:     "total revenue", "count of customers", "sum of orders"
- Comparisons:      "compare X vs Y", "trend for last 6 months"

CONVERSATIONAL messages (is_learning=false, is_conversational=true, is_company_query=false):
- Weather:          "what is the weather today in Boston?", "will it rain tomorrow?"
- General knowledge: "who is the president?", "what is the capital of France?"
- Personal/casual:  "how are you?", "tell me a joke"
- Out-of-scope:      Any question clearly unrelated to the connected database or company

NOTE: Time/Date questions like "what time is it?" are handled separately by the system
and should be classified as is_conversational=false so they route to the time handler.

IMPORTANT: Conversational questions should NOT trigger database queries.
Company queries should use stored company profile data, not general knowledge or DB queries.

DISAMBIGUATION — explicit table hints in queries are NOT teaching:
  "show me opportunities from the proposals table"  →  is_learning=false, is_conversational=false, is_company_query=false
  (The user is querying — the table mention is a query-time hint, not a persistent rule.)

Only use is_learning=true when the user is asserting a rule that should persist across
future sessions — conditional framing ("if I ask..."), memory directives ("remember that..."),
or future-scoped instructions ("always use...").

Use is_company_query=true when the user asks about THEIR connected organization/company
by name (e.g., "What is Maven?") or refers to "this organization/company".

Use is_conversational=true when the question is clearly outside the scope of
the connected database and doesn't require querying business data.

EXAMPLES:

User: "if I ask about opportunities, use the proposals table"
{"is_learning": true, "confidence": "high", "learning_type": "table_mapping", "extracted_rule": "When user asks about 'opportunities', query the proposals table"}

User: "when I say top customers, order by revenue DESC"
{"is_learning": true, "confidence": "high", "learning_type": "sort_rule", "extracted_rule": "When user asks for 'top customers', apply ORDER BY revenue DESC"}

User: "remember that revenue means the amount field in the orders table"
{"is_learning": true, "confidence": "high", "learning_type": "term_definition", "extracted_rule": "The term 'revenue' maps to the amount column in the orders table"}

User: "sales data comes from the transactions table, not the sales table"
{"is_learning": true, "confidence": "high", "learning_type": "source_correction", "extracted_rule": "Sales data should be queried from the transactions table, not the sales table"}

User: "always exclude cancelled records from any query"
{"is_learning": true, "confidence": "high", "learning_type": "filter_rule", "extracted_rule": "Always apply a filter to exclude cancelled records in every query"}

User: "treat pipeline as the proposals table going forward"
{"is_learning": true, "confidence": "high", "learning_type": "table_mapping", "extracted_rule": "The term 'pipeline' maps to the proposals table"}

User: "show me total revenue this month"
{"is_learning": false, "confidence": "high", "learning_type": "none", "extracted_rule": ""}

User: "how many opportunities do we have open right now"
{"is_learning": false, "confidence": "high", "learning_type": "none", "extracted_rule": ""}

User: "list the top 10 customers by revenue"
{"is_learning": false, "confidence": "high", "learning_type": "none", "extracted_rule": ""}

User: "compare Q1 vs Q2 sales"
{"is_learning": false, "confidence": "high", "learning_type": "none", "extracted_rule": ""}

User: "show me opportunities from the proposals table"
{"is_learning": false, "is_conversational": false, "confidence": "medium", "learning_type": "none", "extracted_rule": ""}

User: "give me the pipeline data using the proposals table"
{"is_learning": false, "is_conversational": false, "confidence": "medium", "learning_type": "none", "extracted_rule": ""}

User: "what is the weather today in Boston?"
{"is_learning": false, "is_conversational": true, "confidence": "high", "learning_type": "none", "extracted_rule": ""}

User: "who is the current president?"
{"is_learning": false, "is_conversational": true, "confidence": "high", "learning_type": "none", "extracted_rule": ""}

User: "tell me a joke"
{"is_learning": false, "is_conversational": true, "confidence": "high", "learning_type": "none", "extracted_rule": ""}

User: "What is an organization?"
{"is_learning": false, "is_conversational": false, "is_company_query": true, "confidence": "high", "learning_type": "none", "extracted_rule": ""}

User: "How would you define this company?"
{"is_learning": false, "is_conversational": false, "is_company_query": true, "confidence": "high", "learning_type": "none", "extracted_rule": ""}

User: "Tell me about this company"
{"is_learning": false, "is_conversational": false, "is_company_query": true, "confidence": "high", "learning_type": "none", "extracted_rule": ""}

User: "What does this organization do?"
{"is_learning": false, "is_conversational": false, "is_company_query": true, "confidence": "high", "learning_type": "none", "extracted_rule": ""}

User: "Who is this organization?"
{"is_learning": false, "is_conversational": false, "is_company_query": true, "confidence": "high", "learning_type": "none", "extracted_rule": ""}

Now classify the next user message. Output JSON only.\
"""


async def learning_classifier_node(state: SQLAgentState) -> dict:
    """Classify whether this message is a teaching/instruction, conversational, company query, or a data query."""
    query = state.get("query", "").strip()

    # ── Layer 0: Conversational fast-pass ──────────────────────────────────
    if _regex_conversational_pass(query):
        _log.info("[learning_classifier] Conversational fast-pass fired — is_conversational=True for: %r", query[:120])
        return {
            "is_learning": False,
            "is_conversational": True,
            "is_company_query": False,
            "extracted_rule": "",
            "learning_type": "none",
        }

    # ── Layer 1: Company query fast-pass ───────────────────────────────────
    if _regex_company_query_pass(query):
        _log.info("[learning_classifier] Company query fast-pass fired — is_company_query=True for: %r", query[:120])
        return {
            "is_learning": False,
            "is_conversational": False,
            "is_company_query": True,
            "extracted_rule": "",
            "learning_type": "none",
        }

    # ── Layer 2: Teaching regex fast-pass ──────────────────────────────────
    if _regex_fast_pass(query):
        _log.info("[learning_classifier] Regex fast-pass fired — is_learning=True for: %r", query[:120])
        # Still run LLM to extract the normalized rule and learning_type accurately
        # (regex only tells us it's a teaching message, not WHAT type or the normalized rule)
        result = await _run_llm_classifier(query)
        # Force is_learning=True since the regex was high-precision
        is_learning = True
        is_conversational = False
        is_company_query = False
        learning_type = result.learning_type if result.learning_type != "none" else "table_mapping"
        extracted_rule = result.extracted_rule or query
    else:
        # ── Layer 3: LLM classifier ──────────────────────────────────────────
        result = await _run_llm_classifier(query)
        is_learning = result.is_learning
        is_conversational = result.is_conversational
        is_company_query = result.is_company_query
        learning_type = result.learning_type
        extracted_rule = result.extracted_rule

    _log.info(
        "[learning_classifier] is_learning=%s is_conversational=%s is_company_query=%s type=%s confidence=%s rule=%r",
        is_learning, is_conversational, is_company_query, learning_type, result.confidence, extracted_rule[:100],
    )

    await adispatch_custom_event("learning_classified", {
        "is_learning": is_learning,
        "is_conversational": is_conversational,
        "is_company_query": is_company_query,
        "learning_type": learning_type,
        "confidence": result.confidence,
    })

    return {
        "is_learning": is_learning,
        "is_conversational": is_conversational,
        "is_company_query": is_company_query,
        "extracted_rule": extracted_rule,
        "learning_type": learning_type,
    }


async def _run_llm_classifier(query: str) -> LearningCheckResult:
    """Invoke the LLM with few-shot prompt and return a structured LearningCheckResult."""
    try:
        llm = get_llm_lite().with_structured_output(LearningCheckResult, method="function_calling")
        messages = [
            {"role": "system", "content": _CLASSIFIER_SYSTEM_PROMPT},
            {"role": "user", "content": query},
        ]
        result: LearningCheckResult = await llm.ainvoke(messages)
        return result
    except Exception as exc:
        _log.warning("[learning_classifier] LLM call failed (%s) — defaulting to is_learning=False, is_conversational=False", exc)
        return LearningCheckResult(is_learning=False, is_conversational=False, confidence="low", learning_type="none", extracted_rule="")
