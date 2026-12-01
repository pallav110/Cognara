# models.py
from sqlalchemy import Column, Integer, Text, Float, DateTime, JSON, Boolean
from datetime import datetime, timezone
from hitl_database import Base


def now():
    return datetime.now(timezone.utc)


class Agent1Table(Base):
    __tablename__ = "agent1_tables"

    id                = Column(Text, primary_key=True)
    # Core identity
    record_type       = Column(Text)
    source_agent      = Column(Text)
    status            = Column(Text, default="accepted")
    company_code      = Column(Text)
    # Metadata
    tags              = Column(JSON, default=list)
    tables_meta       = Column(JSON, default=list)
    columns_meta      = Column(JSON, default=list)
    # Universal provenance fields
    embeddingtext     = Column(Text)
    createdat         = Column(Text)
    error             = Column(Text)
    inputhash         = Column(Text)
    fallbackused      = Column(Boolean, default=False)
    reviewrequired    = Column(Boolean, default=False)
    canonicalkey      = Column(Text)
    validatedby       = Column(Text)
    rejectionreason   = Column(Text)
    reviewreason      = Column(Text)
    origin            = Column(Text)
    evidence          = Column(JSON, default=list)
    # structureddata fields
    tablename         = Column(Text, nullable=False)
    schema_name       = Column(Text)                       # schema/database name
    full_name         = Column(Text)                       # schema.tablename
    columns_raw       = Column(JSON, default=list)         # raw column defs from DDL [{name,type,nullable,primary_key}]
    primarykey        = Column(JSON, default=list)
    pk_source         = Column(Text, default="inferred")
    foreignkeys       = Column(JSON, default=list)
    tabletype         = Column(Text)                       # transactional|dimensional|reference|log_event|bridge
    hasstatuscolumn   = Column(Boolean, default=False)
    hastimecolumns    = Column(Boolean, default=False)
    business_purpose  = Column(Text)
    description       = Column(Text)
    annotations       = Column(JSON, default=dict)         # {businesspurpose, possiblealiases, domain}
    possible_aliases  = Column(JSON, default=list)
    domain            = Column(Text)
    # Raw Qdrant payload — full structureddata blob (source of truth)
    structureddata    = Column(JSON, default=dict)
    # Embedding & system
    embedding_text    = Column(Text)
    confidence        = Column(Float, default=0.75)
    embed_status      = Column(Text, default="pending")
    deleted_at        = Column(DateTime, nullable=True)
    created_at        = Column(DateTime, default=now)
    updated_at        = Column(DateTime, default=now, onupdate=now)


class Agent2Column(Base):
    __tablename__ = "agent2_columns"

    id              = Column(Text, primary_key=True)
    # Core identity
    record_type     = Column(Text)                         # "column"
    source_agent    = Column(Text)
    status          = Column(Text, default="accepted")
    company_code    = Column(Text)
    # Metadata
    tags            = Column(JSON, default=list)
    tables_meta     = Column(JSON, default=list)
    columns_meta    = Column(JSON, default=list)
    # Universal provenance fields
    embeddingtext   = Column(Text)
    createdat       = Column(Text)
    error           = Column(Text)
    inputhash       = Column(Text)
    fallbackused    = Column(Boolean, default=False)
    reviewrequired  = Column(Boolean, default=False)
    canonicalkey    = Column(Text)
    validatedby     = Column(Text)
    rejectionreason = Column(Text)
    reviewreason    = Column(Text)
    origin          = Column(Text)
    evidence        = Column(JSON, default=list)
    # structureddata fields
    column_id       = Column(Text)                         # "{table}.{column}"
    table           = Column(Text, nullable=False)
    column          = Column(Text, nullable=False)
    datatype        = Column(Text)
    role            = Column(Text)                         # identifier|metric|temporal|regular
    aggregation     = Column(Text, default="NONE")         # SUM|AVG|COUNT|MIN|MAX|NONE
    nullable        = Column(Boolean, default=True)
    nullhandling    = Column(Text, default="STRICT")       # STRICT|COALESCE|IGNORE
    is_primary      = Column(Boolean, default=False)
    is_foreign      = Column(Boolean, default=False)
    is_identifier   = Column(Boolean, default=False)
    is_metric       = Column(Boolean, default=False)
    is_temporal     = Column(Boolean, default=False)
    is_soft_delete  = Column(Boolean, default=False)
    is_status_flag  = Column(Boolean, default=False)
    semantic_label  = Column(Text)
    business_meaning= Column(Text)
    possible_roles  = Column(JSON, default=list)
    # Raw Qdrant payload — full structureddata blob
    structureddata  = Column(JSON, default=dict)
    # Embedding & system
    embedding_text  = Column(Text)
    confidence      = Column(Float, default=0.9)
    embed_status    = Column(Text, default="pending")
    deleted_at      = Column(DateTime, nullable=True)
    created_at      = Column(DateTime, default=now)
    updated_at      = Column(DateTime, default=now, onupdate=now)


class Agent3Join(Base):
    __tablename__ = "agent3_joins"

    id              = Column(Text, primary_key=True)
    # Core identity
    record_type     = Column(Text)                         # "join"
    source_agent    = Column(Text)
    status          = Column(Text, default="accepted")
    company_code    = Column(Text)
    # Metadata
    tags            = Column(JSON, default=list)
    tables_meta     = Column(JSON, default=list)
    columns_meta    = Column(JSON, default=list)
    # Universal provenance fields
    embeddingtext   = Column(Text)
    createdat       = Column(Text)
    error           = Column(Text)
    inputhash       = Column(Text)
    fallbackused    = Column(Boolean, default=False)
    reviewrequired  = Column(Boolean, default=False)
    canonicalkey    = Column(Text)
    validatedby     = Column(Text)
    rejectionreason = Column(Text)
    reviewreason    = Column(Text)
    evidence        = Column(JSON, default=list)
    # structureddata fields
    left_table      = Column(Text, nullable=False)
    left_column     = Column(Text, nullable=False)
    right_table     = Column(Text, nullable=False)
    right_column    = Column(Text, nullable=False)
    jointype        = Column(Text)                         # INNER|LEFT|RIGHT|FULL
    joinsql         = Column(Text)
    origin          = Column(Text)                         # ddl|heuristic|llm|document
    edgetype        = Column(Text)                         # FK|INFERRED|SEMANTIC
    column_pair_id  = Column(Text)
    reason          = Column(Text)
    flagged_for_review = Column(Boolean, default=False)
    nullable        = Column(Boolean, default=False)
    # Raw Qdrant payload — full structureddata blob
    structureddata  = Column(JSON, default=dict)
    # Embedding & system
    embedding_text  = Column(Text)
    confidence      = Column(Float, default=0.7)
    embed_status    = Column(Text, default="pending")
    deleted_at      = Column(DateTime, nullable=True)
    created_at      = Column(DateTime, default=now)
    updated_at      = Column(DateTime, default=now, onupdate=now)


class Agent4Constraint(Base):
    __tablename__ = "agent4_constraints"

    id                      = Column(Text, primary_key=True)
    # Core identity
    record_type             = Column(Text)                 # "constraint"
    source_agent            = Column(Text)
    status                  = Column(Text, default="accepted")
    company_code            = Column(Text)
    # Metadata
    tags                    = Column(JSON, default=list)
    tables_meta             = Column(JSON, default=list)
    columns_meta            = Column(JSON, default=list)
    # Universal provenance fields
    embeddingtext           = Column(Text)
    createdat               = Column(Text)
    error                   = Column(Text)
    inputhash               = Column(Text)
    fallbackused            = Column(Boolean, default=False)
    reviewrequired          = Column(Boolean, default=False)
    canonicalkey            = Column(Text)
    validatedby             = Column(Text)
    rejectionreason         = Column(Text)
    reviewreason            = Column(Text)
    origin                  = Column(Text)
    evidence                = Column(JSON, default=list)
    # structureddata fields
    table                   = Column(Text, nullable=False)
    column                  = Column(Text, nullable=False)
    column_id               = Column(Text)
    operator                = Column(Text)
    values                  = Column(JSON, default=list)
    sql_fragment            = Column(Text)
    description             = Column(Text)
    business_impact         = Column(Text)
    bound                   = Column(Boolean, default=False)
    is_mandatory_filter     = Column(Boolean, default=False)
    primary_entity          = Column(Text)
    requires_join_table     = Column(Text)                 # table name (not bool)
    requires_join_condition = Column(Text)
    # Raw Qdrant payload — full structureddata blob
    structureddata          = Column(JSON, default=dict)
    # Embedding & system
    embedding_text          = Column(Text)
    confidence              = Column(Float, default=0.95)
    embed_status            = Column(Text, default="pending")
    deleted_at              = Column(DateTime, nullable=True)
    created_at              = Column(DateTime, default=now)
    updated_at              = Column(DateTime, default=now, onupdate=now)


class Agent5Metric(Base):
    __tablename__ = "agent5_metrics"

    id              = Column(Text, primary_key=True)
    # Core identity
    record_type     = Column(Text)                         # "metric"
    source_agent    = Column(Text)
    status          = Column(Text, default="accepted")
    company_code    = Column(Text)
    # Metadata
    tags            = Column(JSON, default=list)
    tables_meta     = Column(JSON, default=list)
    columns_meta    = Column(JSON, default=list)
    # Universal provenance fields
    embeddingtext   = Column(Text)
    createdat       = Column(Text)
    error           = Column(Text)
    inputhash       = Column(Text)
    fallbackused    = Column(Boolean, default=False)
    reviewrequired  = Column(Boolean, default=False)
    canonicalkey    = Column(Text)
    validatedby     = Column(Text)
    rejectionreason = Column(Text)
    reviewreason    = Column(Text)
    origin          = Column(Text)
    evidence        = Column(JSON, default=list)
    # structureddata fields
    metric_name     = Column(Text, nullable=False)
    description     = Column(Text)
    table           = Column(Text, nullable=False)
    column          = Column(Text, nullable=False)
    column_id       = Column(Text)
    aggregation     = Column(Text)                         # SUM|AVG|COUNT|MIN|MAX|RATIO|CUSTOM
    formula         = Column(Text)
    null_handling   = Column(Text, default="STRICT")
    business_context= Column(Text)
    bound           = Column(Boolean, default=False)
    conflict_flag   = Column(Boolean, default=False)
    # Raw Qdrant payload — full structureddata blob
    structureddata  = Column(JSON, default=dict)
    # Embedding & system
    embedding_text  = Column(Text)
    confidence      = Column(Float, default=0.95)
    embed_status    = Column(Text, default="pending")
    deleted_at      = Column(DateTime, nullable=True)
    created_at      = Column(DateTime, default=now)
    updated_at      = Column(DateTime, default=now, onupdate=now)


class Agent6DerivedLogic(Base):
    __tablename__ = "agent6_derived_logic"

    id                      = Column(Text, primary_key=True)
    # Core identity
    record_type             = Column(Text)                 # "derived_logic"
    source_agent            = Column(Text)
    status                  = Column(Text, default="accepted")
    company_code            = Column(Text)
    # Metadata
    tags                    = Column(JSON, default=list)
    tables_meta             = Column(JSON, default=list)
    columns_meta            = Column(JSON, default=list)
    # Universal provenance fields
    embeddingtext           = Column(Text)
    createdat               = Column(Text)
    error                   = Column(Text)
    inputhash               = Column(Text)
    fallbackused            = Column(Boolean, default=False)
    reviewrequired          = Column(Boolean, default=False)
    canonicalkey            = Column(Text)
    validatedby             = Column(Text)
    rejectionreason         = Column(Text)
    reviewreason            = Column(Text)
    origin                  = Column(Text)
    evidence                = Column(JSON, default=list)
    # structureddata fields
    logic_id                = Column(Text)
    description             = Column(Text)
    sql_case_when           = Column(Text)
    affected_columns        = Column(JSON, default=list)
    output_column           = Column(Text)
    unresolved_references   = Column(JSON, default=list)
    business_rationale      = Column(Text)
    has_unresolved          = Column(Boolean, default=False)
    # Raw Qdrant payload — full structureddata blob
    structureddata          = Column(JSON, default=dict)
    # Embedding & system
    embedding_text          = Column(Text)
    confidence              = Column(Float, default=0.95)
    embed_status            = Column(Text, default="pending")
    deleted_at              = Column(DateTime, nullable=True)
    created_at              = Column(DateTime, default=now)
    updated_at              = Column(DateTime, default=now, onupdate=now)


class Agent7BusinessRule(Base):
    __tablename__ = "agent7_business_rules"

    id                      = Column(Text, primary_key=True)
    # Core identity
    record_type             = Column(Text)                 # "business_rule"
    source_agent            = Column(Text)
    status                  = Column(Text, default="accepted")
    company_code            = Column(Text)
    # Metadata
    tags                    = Column(JSON, default=list)
    tables_meta             = Column(JSON, default=list)
    columns_meta            = Column(JSON, default=list)
    # Universal provenance fields
    embeddingtext           = Column(Text)
    createdat               = Column(Text)
    error                   = Column(Text)
    inputhash               = Column(Text)
    fallbackused            = Column(Boolean, default=False)
    reviewrequired          = Column(Boolean, default=False)
    canonicalkey            = Column(Text)
    validatedby             = Column(Text)
    rejectionreason         = Column(Text)
    reviewreason            = Column(Text)
    origin                  = Column(Text)
    evidence                = Column(JSON, default=list)
    # structureddata fields
    rule_id                 = Column(Text)
    rule_type               = Column(Text)
    description             = Column(Text)
    sql_hint                = Column(Text)
    affected_tables         = Column(JSON, default=list)
    affected_columns        = Column(JSON, default=list)
    enforcement_mechanism   = Column(Text)
    business_impact         = Column(Text)
    organizational_context  = Column(Text)
    unknown_tables          = Column(JSON, default=list)
    unknown_columns         = Column(JSON, default=list)
    has_schema_binding      = Column(Boolean, default=False)
    # Raw Qdrant payload — full structureddata blob
    structureddata          = Column(JSON, default=dict)
    # Embedding & system
    embedding_text          = Column(Text)
    confidence              = Column(Float, default=0.98)
    embed_status            = Column(Text, default="pending")
    deleted_at              = Column(DateTime, nullable=True)
    created_at              = Column(DateTime, default=now)
    updated_at              = Column(DateTime, default=now, onupdate=now)


class Agent8RoleMapping(Base):
    __tablename__ = "agent8_role_mappings"

    id                      = Column(Text, primary_key=True)
    # Core identity
    record_type             = Column(Text)                 # "role_mapping"
    source_agent            = Column(Text)
    status                  = Column(Text, default="accepted")
    company_code            = Column(Text)
    # Metadata
    tags                    = Column(JSON, default=list)
    tables_meta             = Column(JSON, default=list)
    columns_meta            = Column(JSON, default=list)
    # Universal provenance fields
    embeddingtext           = Column(Text)
    createdat               = Column(Text)
    error                   = Column(Text)
    inputhash               = Column(Text)
    fallbackused            = Column(Boolean, default=False)
    reviewrequired          = Column(Boolean, default=False)
    canonicalkey            = Column(Text)
    validatedby             = Column(Text)
    rejectionreason         = Column(Text)
    reviewreason            = Column(Text)
    origin                  = Column(Text)
    evidence                = Column(JSON, default=list)
    # structureddata fields
    role_name               = Column(Text, nullable=False)
    description             = Column(Text)
    table                   = Column(Text)
    column                  = Column(Text)
    column_id               = Column(Text)
    match_type              = Column(Text)
    organizational_context  = Column(Text)
    responsibilities        = Column(Text)
    bound                   = Column(Boolean, default=False)
    # Raw Qdrant payload — full structureddata blob
    structureddata          = Column(JSON, default=dict)
    # Embedding & system
    embedding_text          = Column(Text)
    confidence              = Column(Float, default=0.62)
    embed_status            = Column(Text, default="pending")
    deleted_at              = Column(DateTime, nullable=True)
    created_at              = Column(DateTime, default=now)
    updated_at              = Column(DateTime, default=now, onupdate=now)


class Agent9Flow(Base):
    __tablename__ = "agent9_flows"

    id                      = Column(Text, primary_key=True)
    # Core identity
    record_type             = Column(Text)                 # "flow"
    source_agent            = Column(Text)
    status                  = Column(Text, default="accepted")
    company_code            = Column(Text)
    # Metadata
    tags                    = Column(JSON, default=list)
    tables_meta             = Column(JSON, default=list)
    columns_meta            = Column(JSON, default=list)
    # Universal provenance fields
    embeddingtext           = Column(Text)
    createdat               = Column(Text)
    error                   = Column(Text)
    inputhash               = Column(Text)
    fallbackused            = Column(Boolean, default=False)
    reviewrequired          = Column(Boolean, default=False)
    canonicalkey            = Column(Text)
    validatedby             = Column(Text)
    rejectionreason         = Column(Text)
    reviewreason            = Column(Text)
    origin                  = Column(Text)
    evidence                = Column(JSON, default=list)
    # structureddata fields
    flow_name               = Column(Text, nullable=False)
    description             = Column(Text)
    stages                  = Column(JSON, default=list)   # [{order,name,description,is_terminal,column_hint}]
    stage_count             = Column(Integer, default=0)
    terminal_states         = Column(JSON, default=list)
    primary_table           = Column(Text)
    primary_table_bound     = Column(Boolean, default=False)
    status_column           = Column(Text)
    business_context        = Column(Text)
    has_schema_binding      = Column(Boolean, default=False)
    bound_stage_count       = Column(Integer, default=0)
    # Raw Qdrant payload — full structureddata blob
    structureddata          = Column(JSON, default=dict)
    # Embedding & system
    embedding_text          = Column(Text)
    confidence              = Column(Float, default=0.9)
    embed_status            = Column(Text, default="pending")
    deleted_at              = Column(DateTime, nullable=True)
    created_at              = Column(DateTime, default=now)
    updated_at              = Column(DateTime, default=now, onupdate=now)


class Agent10KPI(Base):
    __tablename__ = "agent10_kpis"

    id                      = Column(Text, primary_key=True)
    # Core identity
    record_type             = Column(Text)                 # "kpi"
    source_agent            = Column(Text)
    status                  = Column(Text, default="accepted")
    company_code            = Column(Text)
    # Metadata
    tags                    = Column(JSON, default=list)
    tables_meta             = Column(JSON, default=list)
    columns_meta            = Column(JSON, default=list)
    # Universal provenance fields
    embeddingtext           = Column(Text)
    createdat               = Column(Text)
    error                   = Column(Text)
    inputhash               = Column(Text)
    fallbackused            = Column(Boolean, default=False)
    reviewrequired          = Column(Boolean, default=False)
    canonicalkey            = Column(Text)
    validatedby             = Column(Text)
    rejectionreason         = Column(Text)
    reviewreason            = Column(Text)
    origin                  = Column(Text)
    evidence                = Column(JSON, default=list)
    # structureddata fields
    kpi_name                = Column(Text, nullable=False)
    description             = Column(Text)
    formula                 = Column(Text)
    table_context           = Column(Text)
    dependencies            = Column(JSON, default=list)
    unresolved_dependencies = Column(JSON, default=list)
    unresolved_columns      = Column(JSON, default=list)
    business_impact         = Column(Text)
    has_unresolved          = Column(Boolean, default=False)
    # Raw Qdrant payload — full structureddata blob
    structureddata          = Column(JSON, default=dict)
    # Embedding & system
    embedding_text          = Column(Text)
    confidence              = Column(Float, default=0.98)
    embed_status            = Column(Text, default="pending")
    deleted_at              = Column(DateTime, nullable=True)
    created_at              = Column(DateTime, default=now)
    updated_at              = Column(DateTime, default=now, onupdate=now)


class KBVersion(Base):
    __tablename__ = "kb_versions"

    id             = Column(Integer, primary_key=True, autoincrement=True)
    entry_id       = Column(Text, nullable=False)
    version_number = Column(Integer, nullable=False)
    data_snapshot  = Column(JSON, nullable=False)
    change_summary = Column(Text, default="")
    edited_by      = Column(Text, default="")
    timestamp      = Column(DateTime, default=now)


class KBActivityLog(Base):
    __tablename__ = "kb_activity_log"

    id         = Column(Integer, primary_key=True, autoincrement=True)
    action     = Column(Text, nullable=False)
    entry_id   = Column(Text, nullable=True)
    entry_name = Column(Text, nullable=True)
    detail     = Column(Text, default="")
    edited_by  = Column(Text, default="")
    timestamp  = Column(DateTime, default=now)
