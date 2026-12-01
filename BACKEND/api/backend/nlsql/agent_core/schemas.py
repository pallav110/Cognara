from typing import Optional, Union, List, Literal, Dict, Any
from datetime import datetime
from pydantic import BaseModel


class NLSQLRequest(BaseModel):
    query: Optional[str] = None
    connection_id: int
    chat_history: list[dict] = []   # client-provided fallback when no session_id is given
    session_id: Optional[Union[int, str]] = None  # integer DB ChatSession.id or client-side UUID string
    sql_only: bool = False  # benchmark/preview: force SQL generation path, skip execution

    resume_value: Optional[dict] = None  # set to resume an interrupted graph (clarification / plan approval)


class NLSQLSyncResponse(BaseModel):
    dynamic_plan: list = []
    sql: str
    result: list[dict]
    answer: str
    eval_errors: list[str]
    retry_count: int
    reflection_count: int = 0


# Follow-up type classification
FollowUpType = Literal["new", "refine", "extend", "repeat"]


class StructuredTurnRef(BaseModel):
    """Compact reference for older turns, never LLM-touched"""
    turn_index: int
    metric: str
    key_entities: List[str]
    tables: List[str]
    sql_skeleton: str
    follow_up_type: FollowUpType
    outcome: Literal["success", "failed", "clarified", "meta"]


class KBUsed(BaseModel):
    """KB metrics/rules that were actually used in this turn"""
    metrics: List[str] = []
    joins: List[Dict[str, Any]] = []
    mandatory_filters: List[Dict[str, Any]] = []


class ChartSpec(BaseModel):
    """Chart specification for this turn"""
    plot_type: Optional[str] = None
    x: Optional[str] = None
    y: Optional[str] = None
    title: Optional[str] = None


class Clarification(BaseModel):
    """Single clarification Q&A pair"""
    question: str
    answer: str


class TurnArtifact(BaseModel):
    """Complete artifact for a single assistant turn"""
    turn_index: int
    timestamp: datetime
    user_query: str
    
    # Intent and planning
    structured_intent: Dict[str, Any]  # {metric, key_entities[], complexity, intent_summary, filters[], time_range, dimensions[]}
    grounded_tables: List[str]  # final tables actually used
    kb_used: KBUsed  # used-subset only
    
    # SQL and execution
    generated_sql: Optional[str] = None
    sql_dialect: Optional[str] = None
    sql_skeleton: Optional[str] = None  # SELECT/FROM/WHERE clause shape (no literals)
    
    # Output
    chart_spec: Optional[ChartSpec] = None
    final_response_summary: Optional[str] = None
    why_this_metric: Optional[str] = None
    why_these_tables: Optional[str] = None
    why_this_chart: Optional[str] = None
    user_visible_reasoning_summary: Optional[str] = None
    
    # Interaction
    clarifications: List[Clarification] = []
    outcome: Literal["success", "failed", "clarified", "meta"]
    follow_up_type: FollowUpType


class SessionDigest(BaseModel):
    """Session memory digest that gets rendered into prompts"""
    recent_turns: List[TurnArtifact] = []  # last 3 verbatim turns
    reusable_turns: List[TurnArtifact] = []  # last N successful data turns with full SQL, not rendered into prompts
    older_structured: List[StructuredTurnRef] = []  # <=15 structured refs, never compacted
    older_summary: str = ""  # LLM-compacted prose of evicted turns
    last_compacted_turn_index: Optional[int] = None
