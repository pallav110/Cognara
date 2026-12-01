import os
import re
import time
from typing import List, Dict, Set, Tuple
from collections import defaultdict
from dotenv import dotenv_values
from langchain_openai import ChatOpenAI
from langchain_typesafe import Noul, TypeSafeClassifier

import _setup  # noqa: F401
from paths import DEFAULT_DDL, DEFAULT_JOINS_COMPILER, DEFAULT_JOINS_FIXTURE, ENV_FILE

# ==============================================================================
# 1. CONFIGURATION & KEYS
# ==============================================================================
env_config = dotenv_values(str(ENV_FILE))
OPENAI_KEY = env_config.get("OPENAI_API_KEY") or os.getenv("OPENAI_API_KEY")
JEV_API_KEY = (
    env_config.get("JEV_API_KEY")
    or env_config.get("TYPESAFE_API_KEY")
    or os.getenv("JEV_API_KEY")
    or os.getenv("TYPESAFE_API_KEY")
)
if not JEV_API_KEY:
    raise SystemExit("Set JEV_API_KEY or TYPESAFE_API_KEY in backend/.env (see temp-experiment/README.md).")

DDL_FILE = str(DEFAULT_DDL)
JOINS_FILE = str(DEFAULT_JOINS_COMPILER)

# Initialize GPT Luna (Zero hardcoding, purely for generic NLP reasoning)
llm_luna = ChatOpenAI(
    model="gpt-5.6-luna",
    api_key=OPENAI_KEY,
    temperature=0,
    reasoning_effort="none"
)

# Initialize TypeSafe Jev Classifier
jev_classifier = TypeSafeClassifier(
    api_key=JEV_API_KEY,
    model="jev-latest",
    timeout=60.0
)

# ==============================================================================
# 2. SCHEMA & JOINS GRAPH LOADER (100% GENERIC FOR ANY DATABASE)
# ==============================================================================
def load_schema(ddl_path: str) -> Dict[str, List[str]]:
    """Loads all tables and their columns generically from any SQL DDL export."""
    with open(ddl_path, "r", encoding="utf-8") as f:
        content = f.read()

    table_blocks = re.findall(
        r"CREATE TABLE [`\"]?(\w+)[`\"]?\s*\((.*?)\)\s*ENGINE",
        content,
        re.DOTALL | re.IGNORECASE,
    )

    tables: Dict[str, List[str]] = {}
    for name, body in table_blocks:
        if any(b in name.lower() for b in ["_bkp", "_backup", "temp", "dead_view"]):
            continue

        cols = []
        for line in body.strip().split("\n"):
            line = line.strip()
            col_match = re.match(r"[`\"]?(\w+)[`\"]?\s+([a-zA-Z0-9_()]+)", line)
            if col_match:
                c_name = col_match.group(1)
                if c_name.lower() not in ("primary", "key", "constraint", "unique", "fulltext", "foreign"):
                    cols.append(c_name)

        tables[name] = cols
    return tables


def load_join_graph(joins_path: str) -> Tuple[List[Dict[str, str]], Dict[str, List[str]]]:
    """
    Loads extracted foreign keys from joins file into:
    1. A list of all join relationships
    2. An adjacency map mapping table -> foreign key connections
    """
    joins = []
    table_connections = defaultdict(list)

    if not os.path.exists(joins_path):
        return joins, table_connections

    with open(joins_path, "r", encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line or line.startswith("#"):
                continue
            parts = line.split("=")
            if len(parts) == 2:
                left = parts[0].strip()
                right = parts[1].strip()
                t1 = left.split(".")[0] if "." in left else ""
                t2 = right.split(".")[0] if "." in right else ""
                if len(t1) > 2 and len(t2) > 2 and t1 != t2:
                    join_obj = {
                        "raw": line,
                        "t1": t1,
                        "t2": t2,
                        "left": left,
                        "right": right
                    }
                    joins.append(join_obj)
                    table_connections[t1].append(f"connects to {t2} via {line}")
                    table_connections[t2].append(f"connects to {t1} via {line}")

    return joins, table_connections

# ==============================================================================
# 3. PHASE 1: GENERALIZED QUERY EXPANDER (ZERO HARDCODING)
# ==============================================================================
def inform_query(raw_query: str, llm: ChatOpenAI) -> str:
    """
    100% database-agnostic query expander.
    Transforms raw user query into an explicit conceptual business specification.
    NO table names, NO column names, NO schema-specific keywords are hardcoded.
    """
    generic_prompt = f"""You are a database-agnostic business query analyst.
Your task is to transform a natural language user question into an expanded, semantically explicit business requirement.

Do NOT mention any specific table names, column names, or database technologies.
Instead, clearly describe:
1. Target metric or calculation (e.g. record count, sum of revenue/amounts, average, trend over time).
2. The core business transactions or events involved (e.g. sales transactions, proposals/quotes, purchases/orders, line items).
3. The entities and dimensions to group by or display:
   - When asking for a person/salesperson/representative, explicitly specify identifying the person and displaying their human identity/name.
   - When asking for a client/organization/company, explicitly specify identifying the organization entity and displaying its business/company name.
   - When asking for a product/item, explicitly specify identifying the product record and product name/description.
4. Any time horizons, date filters, or sorting/ranking criteria.

Output 1-2 concise, clear sentences.

User Question: "{raw_query}"

Expanded Business Requirement:"""

    resp = llm.invoke(generic_prompt)
    return resp.content.strip()

# ==============================================================================
# 4. PHASE 2: JEV TABLE GROUNDING (USING SCHEMA + JOIN GRAPH INFORMATION)
# ==============================================================================
def ground_tables_with_jev(
    classifier: TypeSafeClassifier,
    informed_text: str,
    schema: Dict[str, List[str]],
    table_connections: Dict[str, List[str]],
    batch_size: int = 50,
    threshold: float = 0.35,
    top_k: int = 5
) -> List[Tuple[str, float]]:
    """
    Scores all database tables in parallel using Jev Classifier.
    Enriches each table's schema representation with its foreign key connections
    so Jev can understand both internal columns and graph relationships.
    """
    table_summaries = {}
    for name, cols in schema.items():
        col_str = ", ".join(cols[:25])
        conns = table_connections.get(name, [])[:4] # up to 4 key connections
        conn_str = f" | Foreign Keys: {'; '.join(conns)}" if conns else ""
        table_summaries[name] = f"Columns: [{col_str}]{conn_str}"

    table_items = list(table_summaries.items())
    all_scores: Dict[str, float] = {}

    for i in range(0, len(table_items), batch_size):
        chunk = dict(table_items[i : i + batch_size])

        questions = {
            f"need__{tbl}": Noul(
                instructions=f"Is table '{tbl}' ({desc}) needed to answer query: '{informed_text}'?",
                criteria={
                    "true": f"Table '{tbl}' contains data, metrics, or relationships needed for '{informed_text}'",
                    "false": f"Table '{tbl}' is not relevant to '{informed_text}'",
                },
            )
            for tbl, desc in chunk.items()
        }

        response = classifier.invoke(
            {
                "state": {"business_query": informed_text, "candidate_tables": chunk},
                "questions": questions,
            }
        )

        for tbl in chunk:
            q_id = f"need__{tbl}"
            if q_id in response.nouls:
                all_scores[tbl] = response.nouls[q_id].noul

    ranked = sorted(all_scores.items(), key=lambda x: x[1], reverse=True)
    filtered = [x for x in ranked if x[1] >= threshold]
    if len(filtered) < 2:
        filtered = ranked[:max(2, top_k)]
    else:
        filtered = filtered[:top_k]

    return filtered

# ==============================================================================
# 5. PHASE 3: JEV JOIN GROUNDING (USING JEV TO SCORE & SELECT THE RIGHT JOINS)
# ==============================================================================
def ground_joins_with_jev(
    classifier: TypeSafeClassifier,
    informed_text: str,
    grounded_tables: List[str],
    all_joins: List[Dict[str, str]],
    schema: Dict[str, List[str]],
    batch_size: int = 30
) -> Tuple[List[Dict[str, str]], List[str]]:
    """
    Extracts candidate joins connecting grounded tables (direct and 1-hop bridge paths)
    and uses TypeSafe Jev to score and extract the exact right joins needed for the query!
    """
    table_set = set(grounded_tables)
    candidate_joins = []
    bridge_tables = set()

    # 1. Candidate direct joins
    for j in all_joins:
        if j["t1"] in table_set and j["t2"] in table_set and j["t1"] != j["t2"]:
            candidate_joins.append(j)

    # 2. Candidate 1-hop bridge joins if tables might be disconnected
    for t_a in grounded_tables:
        for t_b in grounded_tables:
            if t_a == t_b:
                continue
            has_direct = any((j["t1"] == t_a and j["t2"] == t_b) or (j["t1"] == t_b and j["t2"] == t_a) for j in candidate_joins)
            if not has_direct:
                for j1 in all_joins:
                    for j2 in all_joins:
                        if (j1["t1"] == t_a or j1["t2"] == t_a) and (j2["t1"] == t_b or j2["t2"] == t_b):
                            cand1 = j1["t2"] if j1["t1"] == t_a else j1["t1"]
                            cand2 = j2["t2"] if j2["t1"] == t_b else j2["t1"]
                            if cand1 == cand2 and cand1 not in table_set and cand1 in schema:
                                bridge_tables.add(cand1)
                                candidate_joins.append(j1)
                                candidate_joins.append(j2)

    # Deduplicate candidate joins by raw string
    unique_candidates = []
    seen = set()
    for j in candidate_joins:
        if j["raw"] not in seen:
            seen.add(j["raw"])
            unique_candidates.append(j)

    if not unique_candidates:
        return [], list(bridge_tables)

    # 3. Use Jev Classifier to score and select the right joins!
    # Formulate Noul evaluation for each candidate join
    join_scores = {}
    for i in range(0, len(unique_candidates), batch_size):
        chunk = unique_candidates[i : i + batch_size]
        questions = {
            f"join__{idx}": Noul(
                instructions=f"Is the join relation '{j['raw']}' the correct relationship to connect entities to answer: '{informed_text}'?",
                criteria={
                    "true": f"This join relationship correctly connects the required tables/entities for '{informed_text}'",
                    "false": f"This join is not the intended relationship or is irrelevant for '{informed_text}'",
                }
            )
            for idx, j in enumerate(chunk)
        }

        response = classifier.invoke(
            {
                "state": {"query": informed_text, "candidate_joins": [j["raw"] for j in chunk]},
                "questions": questions,
            }
        )

        for idx, j in enumerate(chunk):
            q_id = f"join__{idx}"
            if q_id in response.nouls:
                join_scores[j["raw"]] = (j, response.nouls[q_id].noul)

    # Rank joins by Jev probability
    ranked_joins = sorted(join_scores.values(), key=lambda x: x[1], reverse=True)
    
    # Filter joins with confidence >= 0.40 (or top joins)
    selected_joins = [item[0] for item in ranked_joins if item[1] >= 0.40]
    if not selected_joins and ranked_joins:
        selected_joins = [ranked_joins[0][0]]

    return selected_joins, list(bridge_tables)

# ==============================================================================
# 6. PHASE 4: FINAL SQL SYNTHESIS (GPT LUNA)
# ==============================================================================
def generate_sql(
    original_query: str,
    informed_query: str,
    grounded_tables: List[str],
    bridge_tables: List[str],
    schema: Dict[str, List[str]],
    selected_joins: List[Dict[str, str]],
    llm: ChatOpenAI
) -> str:
    """
    Synthesizes clean MySQL query using only the Jev-grounded schema + Jev-selected joins.
    """
    all_active_tables = list(dict.fromkeys(grounded_tables + [b for b in bridge_tables if b in schema]))
    table_schemas = []
    for t in all_active_tables:
        if t in schema:
            cols = ", ".join(schema[t])
            table_schemas.append(f"- Table `{t}`: [{cols}]")

    schema_str = "\n".join(table_schemas)
    joins_str = "\n".join([f"- {j['raw']}" for j in selected_joins]) if selected_joins else "No multi-table joins required."

    prompt = f"""You are an expert MySQL database developer.
Write a valid, optimal MySQL query to answer the user request based ONLY on the provided grounded schema and joins.

User Request: "{original_query}"
Underlying Semantic Need: "{informed_query}"

Grounded Tables & Available Columns:
{schema_str}

Grounded Join Relationships (selected by schema classifier):
{joins_str}

Instructions:
1. ONLY use tables and columns listed in the Grounded Tables.
2. Use proper MySQL JOIN syntax matching the grounded join relationships.
3. Handle soft deletes where `deleted_at` exists in a table (`WHERE table.deleted_at IS NULL`).
4. If querying an organization table with `is_testing_account`, filter `is_testing_account = 0`.
5. Apply appropriate aggregations (SUM, COUNT, etc.), GROUP BY, ORDER BY, and LIMIT.
6. Return ONLY the raw SQL query. No explanations, no markdown formatting.

MySQL Query:"""

    resp = llm.invoke(prompt)
    raw_sql = resp.content.strip()
    if raw_sql.startswith("```"):
        raw_sql = re.sub(r"^```[a-zA-Z]*\n", "", raw_sql)
        raw_sql = re.sub(r"\n```$", "", raw_sql)
    return raw_sql.strip()

# ==============================================================================
# 7. EXPERIMENTAL BENCHMARK
# ==============================================================================
def run_experiment():
    print("=" * 80)
    print("GENERALIZED NL2SQL PIPELINE: JEV (TABLES & JOINS) + GPT LUNA (LITE LLM)")
    print("=" * 80)

    print("\n[Loading Schema and Join Graph]")
    schema = load_schema(DDL_FILE)
    joins, table_connections = load_join_graph(JOINS_FILE)
    print(f"Loaded {len(schema)} active tables and {len(joins)} foreign key join rules into graph.")

    queries = [
        "give me total proposals as of today.",
        "give me top salesperson of all time.",
        "give me top 5 most sold products.",
        "give me top 10 client organizations.",
        "give me revenue trend for the past 2 years."
    ]

    for idx, q in enumerate(queries, 1):
        print("\n" + "=" * 80)
        print(f"QUESTION {idx}: \"{q}\"")
        print("=" * 80)

        # Phase 1: Generalized Query Expander (Zero Hardcoding)
        t0 = time.time()
        informed = inform_query(q, llm_luna)
        t_inform = time.time() - t0
        print(f"\n1. GENERALIZED QUERY EXPANSION (Luna, {t_inform:.2f}s):")
        print(f"   -> {informed}")

        # Phase 2: Table Grounding with Jev (Columns + Foreign Key Graph Context)
        t1 = time.time()
        grounded = ground_tables_with_jev(
            jev_classifier, 
            informed, 
            schema, 
            table_connections, 
            batch_size=50, 
            threshold=0.35, 
            top_k=4
        )
        t_jev_tables = time.time() - t1
        grounded_table_names = [t[0] for t in grounded]
        print(f"\n2. JEV TABLE GROUNDING across {len(schema)} tables ({t_jev_tables:.2f}s):")
        for tname, prob in grounded:
            print(f"   - {tname:32s} [P = {prob:.4f}]")

        # Phase 3: Join Grounding with Jev (Using Jev to Score & Pick Candidate Joins)
        t2 = time.time()
        selected_joins, bridges = ground_joins_with_jev(
            jev_classifier,
            informed,
            grounded_table_names,
            joins,
            schema
        )
        t_jev_joins = time.time() - t2
        print(f"\n3. JEV JOIN GROUNDING ({t_jev_joins:.2f}s):")
        if bridges:
            print(f"   - Bridge tables identified: {', '.join(bridges)}")
        if selected_joins:
            for j in selected_joins:
                print(f"   - {j['raw']}")
        else:
            print("   - No multi-table join required (single entity)")

        # Phase 4: Final SQL Generation (GPT Luna)
        t3 = time.time()
        final_sql = generate_sql(q, informed, grounded_table_names, bridges, schema, selected_joins, llm_luna)
        t_sql = time.time() - t3
        total_time = t_inform + t_jev_tables + t_jev_joins + t_sql

        print(f"\n4. GPT LUNA FINAL SQL SYNTHESIS ({t_sql:.2f}s):")
        print("-" * 70)
        print(final_sql)
        print("-" * 70)
        print(f"Total Latency: {total_time:.2f}s (Jev Grounding: {t_jev_tables + t_jev_joins:.2f}s | Luna LLM: {t_inform + t_sql:.2f}s)")

if __name__ == "__main__":
    run_experiment()
