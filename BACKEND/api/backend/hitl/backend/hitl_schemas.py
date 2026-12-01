from pydantic import BaseModel
from typing import Optional, List


class Agent1TableIn(BaseModel):
    tablename: str
    primarykey: Optional[List[str]] = []
    pk_source: Optional[str] = "inferred"
    foreignkeys: Optional[List[dict]] = []
    tabletype: Optional[str] = None
    hasstatuscolumn: Optional[bool] = False
    hastimecolumns: Optional[bool] = False
    business_purpose: Optional[str] = None
    embedding_text: Optional[str] = None
    confidence: Optional[float] = 0.75


class Agent2ColumnIn(BaseModel):
    table: str
    column: str
    datatype: Optional[str] = None
    role: Optional[str] = None
    aggregation: Optional[str] = "NONE"
    nullable: Optional[bool] = True
    nullhandling: Optional[str] = "STRICT"
    embedding_text: Optional[str] = None
    confidence: Optional[float] = 0.9


class Agent3JoinIn(BaseModel):
    left_table: str
    left_column: str
    right_table: str
    right_column: str
    jointype: Optional[str] = None
    joinsql: Optional[str] = None
    origin: Optional[str] = None
    edgetype: Optional[str] = None
    nullable: Optional[bool] = False
    embedding_text: Optional[str] = None
    confidence: Optional[float] = 0.7


class Agent4ConstraintIn(BaseModel):
    table: str
    column: str
    column_id: Optional[str] = None
    operator: Optional[str] = None
    values: Optional[List] = []
    sql_fragment: Optional[str] = None
    description: Optional[str] = None
    bound: Optional[bool] = False
    is_mandatory_filter: Optional[bool] = False
    primary_entity: Optional[str] = None
    requires_join_table: Optional[bool] = False
    requires_join_condition: Optional[str] = None
    embedding_text: Optional[str] = None
    confidence: Optional[float] = 0.95


class Agent5MetricIn(BaseModel):
    metric_name: str
    description: Optional[str] = None
    table: str
    column: str
    column_id: Optional[str] = None
    aggregation: Optional[str] = None
    formula: Optional[str] = None
    null_handling: Optional[str] = "STRICT"
    bound: Optional[bool] = False
    conflict_flag: Optional[bool] = False
    embedding_text: Optional[str] = None
    confidence: Optional[float] = 0.95


class Agent6DerivedLogicIn(BaseModel):
    logic_id: Optional[str] = None
    description: Optional[str] = None
    sql_case_when: Optional[str] = None
    affected_columns: Optional[List[str]] = []
    output_column: Optional[str] = None
    unresolved_references: Optional[List] = []
    has_unresolved: Optional[bool] = False
    embedding_text: Optional[str] = None
    confidence: Optional[float] = 0.95


class Agent7BusinessRuleIn(BaseModel):
    rule_id: Optional[str] = None
    rule_type: Optional[str] = None
    description: Optional[str] = None
    sql_hint: Optional[str] = None
    affected_tables: Optional[List[str]] = []
    affected_columns: Optional[List[str]] = []
    unknown_tables: Optional[List[str]] = []
    unknown_columns: Optional[List[str]] = []
    has_schema_binding: Optional[bool] = False
    embedding_text: Optional[str] = None
    confidence: Optional[float] = 0.98


class Agent8RoleMappingIn(BaseModel):
    role_name: str
    description: Optional[str] = None
    table: Optional[str] = None
    column: Optional[str] = None
    column_id: Optional[str] = None
    match_type: Optional[str] = None
    bound: Optional[bool] = False
    embedding_text: Optional[str] = None
    confidence: Optional[float] = 0.62


class Agent9FlowIn(BaseModel):
    flow_name: str
    description: Optional[str] = None
    stages: Optional[List[str]] = []
    stage_count: Optional[int] = 0
    terminal_states: Optional[List[str]] = []
    primary_table: Optional[str] = None
    primary_table_bound: Optional[bool] = False
    status_column: Optional[str] = None
    has_schema_binding: Optional[bool] = False
    bound_stage_count: Optional[int] = 0
    embedding_text: Optional[str] = None
    confidence: Optional[float] = 0.9


class Agent10KPIIn(BaseModel):
    kpi_name: str
    description: Optional[str] = None
    formula: Optional[str] = None
    table_context: Optional[str] = None
    dependencies: Optional[List] = []
    unresolved_dependencies: Optional[List] = []
    unresolved_columns: Optional[List] = []
    has_unresolved: Optional[bool] = False
    embedding_text: Optional[str] = None
    confidence: Optional[float] = 0.98


class AIGenerateFormRequest(BaseModel):
    prompt: str
    agent: str


class AIChatRequest(BaseModel):
    message: str
    history: Optional[List[dict]] = []
    agent: Optional[str] = None
    company_code: Optional[str] = None
    active_record: Optional[dict] = None  # full record currently viewed in detail panel
