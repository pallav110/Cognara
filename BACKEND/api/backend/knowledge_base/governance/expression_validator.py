"""
AST-based expression validator for metric and formula expressions using sqlglot.

Validates metric and formula expressions against schema catalog and accepted tables.
Performs construct allowlisting, identifier resolution, division-by-zero protection,
and dependency extraction without executing SQL against the database.
"""

from enum import Enum
from typing import Any, Dict, List, Optional, Set
from pydantic import BaseModel, Field
import sqlglot
from sqlglot import exp, errors

from knowledge_base.governance.schema_catalog import SchemaCatalog
from knowledge_base.governance.utils import generate_entity_key


class ExpressionValidationStatus(str, Enum):
    VALID = "valid"
    VALID_WITH_WARNING = "valid_with_warning"
    AMBIGUOUS = "ambiguous"
    INVALID = "invalid"


class ColumnBinding(BaseModel):
    identifier: str
    resolved_table: Optional[str] = None
    resolved_column: Optional[str] = None
    ambiguous_candidates: List[Dict[str, Any]] = Field(default_factory=list)


class ExpressionValidation(BaseModel):
    status: ExpressionValidationStatus
    ast_repr: Optional[str] = None
    bindings: List[ColumnBinding] = Field(default_factory=list)
    errors: List[str] = Field(default_factory=list)
    warnings: List[str] = Field(default_factory=list)
    dependency_keys: List[str] = Field(default_factory=list)
    finding_codes: List[str] = Field(default_factory=list)


ALLOWED_FUNCTIONS: Set[str] = {
    "COALESCE",
    "NULLIF",
    "IFNULL",
    "DATE_TRUNC",
    "DATETRUNC",
    "DATE_FORMAT",
    "DATEFORMAT",
    "TIME_TO_STR",
    "TIMETOSTR",
    "STR_TO_TIME",
    "STRTOTIME",
    "TSORDSTOTIMESTAMP",
    "TS_OR_DS_TO_TIMESTAMP",
    "TO_TIMESTAMP",
    "DATEDIFF",
    "YEAR",
    "MONTH",
    "DAY",
    "CAST",
    "IIF",
    "IF",
    "CASE",
    "WHEN",
    "THEN",
    "ELSE",
    "END",
    "SUM",
    "COUNT",
    "AVG",
    "MIN",
    "MAX",
    "CONCAT",
    "ROUND",
    "FLOOR",
    "CEIL",
    "CEILING",
    "ABS",
}


def validate_metric_expression(
    formula_sql: str,
    *,
    catalog: SchemaCatalog,
    accepted_tables: Set[str],
    target_table: Optional[str] = None,
    dialect: str = "mysql",
) -> ExpressionValidation:
    """
    Validate a metric/formula expression using sqlglot AST parsing.

    Validation steps:
    1. Parse formula with sqlglot. Reject parse failures or multi-statement expressions.
       Auto-wraps bare formulas in SELECT projection if needed.
    2. Reject disallowed SQL constructs (Subqueries, nested SELECT, DDL/DML, comments).
    3. Validate function allowlist.
    4. Resolve column references against catalog and accepted tables (using target_table auto-bind if ambiguous).
    5. Flag division-by-zero risks.
    6. Extract dependency keys.
    7. Determine overall validation status.
    """
    if not formula_sql or not formula_sql.strip():
        return ExpressionValidation(
            status=ExpressionValidationStatus.INVALID,
            errors=["Empty formula expression"],
            finding_codes=["invalid_parse"],
        )

    # Comments check before or after parse
    if "--" in formula_sql or "/*" in formula_sql:
        return ExpressionValidation(
            status=ExpressionValidationStatus.INVALID,
            errors=["Comments are not allowed in metric formulas"],
            finding_codes=["disallowed_sql_construct"],
        )

    clean_sql = formula_sql.strip()

    # Mongo metrics are catalog/doc oriented — sqlglot MySQL/Postgres parsing is not required.
    if str(dialect or "").strip().lower() == "mongodb":
        return ExpressionValidation(
            status=ExpressionValidationStatus.VALID_WITH_WARNING,
            warnings=["MongoDB metric formulas are not SQL-validated; accepted as catalog/doc expression."],
            finding_codes=["mongo_expression_soft_skip"],
            dependency_keys=[],
        )

    # 1. Parse AST (with bare formula auto-wrapping support)
    statements = []
    is_auto_wrapped = False
    try:
        statements = sqlglot.parse(clean_sql, read=dialect)
        statements = [stmt for stmt in statements if stmt is not None]
    except Exception:
        statements = []

    if not statements or not clean_sql.upper().startswith("SELECT"):
        wrapped_sql = f"SELECT {clean_sql} FROM dual"
        try:
            wrapped_stmts = sqlglot.parse(wrapped_sql, read=dialect)
            wrapped_stmts = [stmt for stmt in wrapped_stmts if stmt is not None]
            if wrapped_stmts and len(wrapped_stmts) == 1:
                statements = wrapped_stmts
                is_auto_wrapped = True
        except Exception:
            pass

    if not statements:
        return ExpressionValidation(
            status=ExpressionValidationStatus.INVALID,
            errors=["Failed to parse valid SQL expression"],
            finding_codes=["invalid_parse"],
        )

    if len(statements) > 1:
        return ExpressionValidation(
            status=ExpressionValidationStatus.INVALID,
            errors=["Multi-statement SQL expressions are not allowed"],
            finding_codes=["disallowed_sql_construct"],
        )

    ast = statements[0]
    ast_repr = repr(ast)

    finding_codes: List[str] = []
    err_list: List[str] = []
    warn_list: List[str] = []
    bindings: List[ColumnBinding] = []

    # 2. Construct Checks & Function Allowlist
    for node in ast.walk():
        # Disallowed query / DDL / DML types
        # Note: Auto-wrapped top-level SELECT projection is allowed. Explicit SELECT statements / subqueries / UNIONs are disallowed.
        if isinstance(node, (exp.Subquery, exp.Union, exp.DerivedTable)):
            err_list.append("Subqueries and UNION statements are not allowed in metric formulas")
            finding_codes.append("disallowed_sql_construct")
        elif isinstance(node, exp.Select):
            if not is_auto_wrapped or node is not ast:
                err_list.append("Subqueries and SELECT statements are not allowed in metric formulas")
                finding_codes.append("disallowed_sql_construct")
        elif isinstance(node, (exp.Drop, exp.Create, exp.Alter, exp.Insert, exp.Update, exp.Delete, exp.Command, exp.TruncateTable)):
            err_list.append("DDL and DML statements are not allowed in metric formulas")
            finding_codes.append("disallowed_sql_construct")

        # Function Allowlist Check.
        # sqlglot models AND/OR/XOR as Func (Connector). Those are operators, not UDFs —
        # on-time / compound CASE WHEN metrics must keep them.
        if isinstance(node, (exp.Connector, exp.Not)):
            continue
        func_name = None
        if isinstance(node, exp.Cast):
            func_name = "CAST"
        elif isinstance(node, exp.Case):
            func_name = "CASE"
        elif isinstance(node, exp.If):
            func_name = "IF"
        elif isinstance(node, exp.Anonymous):
            func_name = (node.name or str(node.this)).upper()
        elif isinstance(node, exp.Func):
            fn_key = (getattr(node, "key", "") or (node.sql_name().upper() if hasattr(node, "sql_name") else "")).upper()
            if fn_key == "TIME_TO_STR":
                func_name = "DATE_FORMAT"
            elif fn_key == "STR_TO_TIME":
                func_name = "DATE_FORMAT"
            else:
                func_name = fn_key

        if func_name and func_name not in ALLOWED_FUNCTIONS:
            err_list.append(f"Function '{func_name}' is not in the allowed functions list")
            finding_codes.append("disallowed_sql_construct")

    # 3. Column Resolution
    for node in ast.walk():
        if not isinstance(node, exp.Column):
            continue

        tbl_name = node.text("table") if node.table else None
        col_name = node.text("this") or node.name or ""

        # Ignore dummy table/column references introduced by dual wrapper
        if (tbl_name and tbl_name.lower() == "dual") or col_name.lower() == "dual":
            continue

        if tbl_name:
            # Qualified column: table.column
            ident = f"{tbl_name}.{col_name}"
            if catalog.has_table(tbl_name) and catalog.has_endpoint(tbl_name, col_name):
                tbl_spec = catalog.get_table(tbl_name)
                col_spec = tbl_spec.get_column(col_name) if tbl_spec else None
                resolved_tbl = tbl_spec.name if tbl_spec else tbl_name
                resolved_col = col_spec.name if col_spec else col_name
                bindings.append(
                    ColumnBinding(
                        identifier=ident,
                        resolved_table=resolved_tbl,
                        resolved_column=resolved_col,
                    )
                )
            else:
                err_list.append(f"Unknown table or column identifier '{ident}'")
                finding_codes.append("unknown_identifier")
                bindings.append(ColumnBinding(identifier=ident))
        else:
            # Unqualified column: search in accepted_tables
            ident = col_name
            matching_candidates: List[Dict[str, Any]] = []
            for acc_tbl in accepted_tables:
                if catalog.has_endpoint(acc_tbl, col_name):
                    tbl_spec = catalog.get_table(acc_tbl)
                    col_spec = tbl_spec.get_column(col_name) if tbl_spec else None
                    if tbl_spec and col_spec:
                        matching_candidates.append(
                            {"table": tbl_spec.name, "column": col_spec.name}
                        )

            if len(matching_candidates) == 1:
                bindings.append(
                    ColumnBinding(
                        identifier=ident,
                        resolved_table=matching_candidates[0]["table"],
                        resolved_column=matching_candidates[0]["column"],
                    )
                )
            elif len(matching_candidates) > 1:
                target_match = None
                if target_table and target_table.strip():
                    norm_target = target_table.strip().lower()
                    for cand in matching_candidates:
                        if cand["table"].lower() == norm_target:
                            target_match = cand
                            break

                if target_match:
                    bindings.append(
                        ColumnBinding(
                            identifier=ident,
                            resolved_table=target_match["table"],
                            resolved_column=target_match["column"],
                        )
                    )
                    warn_list.append(
                        f"Auto-bound ambiguous column reference '{col_name}' to target table '{target_match['table']}'"
                    )
                else:
                    err_list.append(
                        f"Ambiguous column reference '{col_name}' matches multiple tables: "
                        f"{[c['table'] for c in matching_candidates]}"
                    )
                    finding_codes.append("ambiguous_identifier")
                    bindings.append(
                        ColumnBinding(
                            identifier=ident,
                            ambiguous_candidates=matching_candidates,
                        )
                    )
            else:
                err_list.append(f"Unknown column identifier '{col_name}'")
                finding_codes.append("unknown_identifier")
                bindings.append(ColumnBinding(identifier=ident))

    # 4. Division-by-zero risk check
    for node in ast.walk():
        if isinstance(node, exp.Div):
            divisor = node.expression
            if isinstance(divisor, exp.Literal) and divisor.is_number:
                if str(divisor.this) in ("0", "0.0"):
                    warn_list.append("Division by literal zero detected")
                    finding_codes.append("division_by_zero_warning")
            else:
                # Check if divisor contains columns
                has_cols = any(isinstance(n, exp.Column) for n in divisor.walk())
                if has_cols:
                    # Check if protected by NULLIF or IFNULL or COALESCE in ancestry up to node
                    protected = False
                    curr = divisor
                    while curr is not None and curr is not node:
                        if isinstance(curr, (exp.Func, exp.Anonymous)):
                            fn_key = (getattr(curr, "key", "") or getattr(curr, "name", "") or "").upper()
                            if fn_key in {"NULLIF", "IFNULL", "COALESCE", "NVL", "IF"}:
                                protected = True
                                break
                        curr = curr.parent
                    if not protected:
                        warn_list.append(
                            "Division by expression containing column reference without NULLIF/IFNULL protection"
                        )
                        finding_codes.append("division_by_zero_warning")

    # 5. Dependency extraction
    dep_keys: List[str] = []
    seen_deps: Set[str] = set()
    for b in bindings:
        if b.resolved_table and b.resolved_column:
            key = generate_entity_key("column", b.resolved_table, b.resolved_column)
            if key not in seen_deps:
                seen_deps.add(key)
                dep_keys.append(key)

    # 6. Status determination
    # Deduplicate finding codes keeping order
    unique_findings: List[str] = []
    for f in finding_codes:
        if f not in unique_findings:
            unique_findings.append(f)

    if any(
        f.startswith("invalid_") or f.startswith("disallowed_") or f.startswith("unknown_")
        for f in unique_findings
    ):
        status = ExpressionValidationStatus.INVALID
    elif any(f.startswith("ambiguous_") for f in unique_findings):
        status = ExpressionValidationStatus.AMBIGUOUS
    elif any(f.endswith("_warning") for f in unique_findings):
        status = ExpressionValidationStatus.VALID_WITH_WARNING
    else:
        status = ExpressionValidationStatus.VALID

    return ExpressionValidation(
        status=status,
        ast_repr=ast_repr,
        bindings=bindings,
        errors=err_list,
        warnings=warn_list,
        dependency_keys=dep_keys,
        finding_codes=unique_findings,
    )
