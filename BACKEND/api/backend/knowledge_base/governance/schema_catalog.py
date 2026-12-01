"""
Schema Catalog for the KB Pipeline Governance Layer.

Parses schema_snapshot_json into immutable, typed lookup structures.
Validates table/column references and prevents injection of uncatalogued SQL fragments.
"""

import re
from typing import Any, Dict, List, Literal, Optional
from pydantic import BaseModel, Field

from knowledge_base.governance.utils import canon_ident, safe_json_loads


TypeFamily = Literal[
    "integer", "decimal", "string", "date", "datetime", "boolean", "json", "unknown"
]


def _qualified_ident(ident: str | None) -> str:
    """Normalize quoted qualified names while preserving schema identity."""
    text = str(ident or "").strip()
    if not text:
        return ""
    parts = []
    for part in text.split("."):
        clean = part.strip().strip('`"\'[]').strip()
        if clean:
            parts.append(clean.lower())
    return ".".join(parts)


def _bare_ident(ident: str | None) -> str:
    return _qualified_ident(ident).rsplit(".", 1)[-1]


def infer_type_family(data_type: str | None) -> TypeFamily:
    """Infer coarse type family from dialect SQL data type string."""
    if not data_type:
        return "unknown"
    dt = data_type.lower()
    if any(t in dt for t in ("bool", "boolean")) or bool(re.search(r"\btinyint\(1\)", dt)):
        return "boolean"
    # Datetime families before integer: "int" is a substring of "timestamp"/"datetime".
    if "datetime" in dt or "timestamp" in dt:
        return "datetime"
    if "date" in dt:
        return "date"
    if any(t in dt for t in ("int", "tinyint", "smallint", "bigint", "serial")):
        return "integer"
    if any(t in dt for t in ("decimal", "numeric", "float", "double", "real")):
        return "decimal"
    if any(t in dt for t in ("varchar", "char", "text", "enum", "clob", "string")):
        return "string"
    if "json" in dt:
        return "json"
    return "unknown"


class ColumnSpec(BaseModel):
    table: str
    name: str
    type_family: TypeFamily = "unknown"
    data_type: str = "VARCHAR(255)"
    nullable: bool = True
    is_primary_key: bool = False
    is_unique: bool = False
    is_sensitive: bool = False
    comment: Optional[str] = None
    default: Any = None

    @property
    def norm_name(self) -> str:
        return canon_ident(self.name)


class TableSpec(BaseModel):
    name: str
    columns: Dict[str, ColumnSpec] = Field(default_factory=dict)  # norm_name -> ColumnSpec
    comment: Optional[str] = None

    @property
    def norm_name(self) -> str:
        return canon_ident(self.name)

    def get_column(self, col_name: str) -> Optional[ColumnSpec]:
        return self.columns.get(canon_ident(col_name))


class ForeignKeySpec(BaseModel):
    constraint_name: Optional[str] = None
    left_table: str
    left_columns: List[str]
    right_table: str
    right_columns: List[str]


class SchemaCatalog(BaseModel):
    dialect: str = "mysql"
    tables: Dict[str, TableSpec] = Field(default_factory=dict)  # norm_table -> TableSpec
    foreign_keys: List[ForeignKeySpec] = Field(default_factory=list)

    @staticmethod
    def normalize_snapshot(snapshot: dict[str, Any] | str) -> dict[str, Any]:
        """Return the versioned Stage 2 schema shape used by every consumer.

        Version 1 runs stored foreign keys inside each table while the catalog
        only read a top-level list.  Normalization keeps those durable runs
        readable and gives new runs one unambiguous representation.
        """
        raw = safe_json_loads(snapshot, default={}) if isinstance(snapshot, str) else (snapshot or {})
        if not isinstance(raw, dict):
            raw = {}

        raw_tables = raw.get("tables", raw)
        tables: Dict[str, Dict[str, Any]] = {}
        foreign_keys: List[Dict[str, Any]] = []

        if isinstance(raw_tables, dict):
            for table_name, table_info in raw_tables.items():
                if not isinstance(table_info, dict):
                    table_info = {}
                table = dict(table_info)
                nested_fks = table.pop("foreign_keys", []) or []
                tables[str(table_name)] = table
                for fk in nested_fks if isinstance(nested_fks, list) else []:
                    if not isinstance(fk, dict):
                        continue
                    foreign_keys.append({
                        "constraint_name": fk.get("constraint_name"),
                        "left_table": fk.get("left_table") or table_name,
                        "left_columns": fk.get("left_columns") or [fk.get("left_column") or fk.get("column")],
                        "right_table": fk.get("right_table") or fk.get("ref_table"),
                        "right_columns": fk.get("right_columns") or [fk.get("right_column") or fk.get("ref_column")],
                    })

        top_level_fks = raw.get("foreign_keys", [])
        if isinstance(top_level_fks, list):
            foreign_keys.extend(fk for fk in top_level_fks if isinstance(fk, dict))

        normalized_fks: List[Dict[str, Any]] = []
        seen = set()
        for fk in foreign_keys:
            left_table = fk.get("left_table") or fk.get("table") or fk.get("tablename")
            right_table = fk.get("right_table") or fk.get("ref_table")
            left_columns = fk.get("left_columns") or [fk.get("left_column") or fk.get("column")]
            right_columns = fk.get("right_columns") or [fk.get("right_column") or fk.get("ref_column")]
            left_columns = [str(value) for value in left_columns if value]
            right_columns = [str(value) for value in right_columns if value]
            if not left_table or not right_table or not left_columns or not right_columns:
                continue
            key = (
                canon_ident(str(left_table)), tuple(canon_ident(value) for value in left_columns),
                canon_ident(str(right_table)), tuple(canon_ident(value) for value in right_columns),
            )
            if key in seen:
                continue
            seen.add(key)
            normalized_fks.append({
                "constraint_name": fk.get("constraint_name"),
                "left_table": str(left_table),
                "left_columns": left_columns,
                "right_table": str(right_table),
                "right_columns": right_columns,
            })

        return {
            "schema_snapshot_version": 2,
            "dialect": str(raw.get("dialect") or "mysql").lower(),
            "tables": tables,
            "foreign_keys": normalized_fks,
        }

    @classmethod
    def from_snapshot(cls, snapshot: dict[str, Any] | str, dialect: str | None = None) -> "SchemaCatalog":
        data = cls.normalize_snapshot(snapshot)

        resolved_dialect = str(dialect or data.get("dialect") or "mysql").lower()
        if resolved_dialect == "mongodb" or any(
            isinstance(t, dict) and t.get("fields") and not t.get("columns")
            for t in (data.get("tables") or {}).values()
            if isinstance(data.get("tables"), dict)
        ):
            from knowledge_base.governance.mongo_schema_bridge import ensure_snapshot_columns

            data = ensure_snapshot_columns({**data, "dialect": resolved_dialect or data.get("dialect")})

        tables_data = data.get("tables", data)
        parsed_tables: Dict[str, TableSpec] = {}

        if isinstance(tables_data, dict):
            for t_name, t_info in tables_data.items():
                norm_t = canon_ident(t_name)
                parsed_cols: Dict[str, ColumnSpec] = {}

                cols_data = t_info.get("columns", []) if isinstance(t_info, dict) else []
                if isinstance(cols_data, dict):
                    cols_data = [
                        {
                            "name": col_name,
                            **(
                                col_info
                                if isinstance(col_info, dict)
                                else {"type": col_info}
                            ),
                        }
                        for col_name, col_info in cols_data.items()
                    ]
                if isinstance(cols_data, list):
                    for c_item in cols_data:
                        if isinstance(c_item, str):
                            c_spec = ColumnSpec(
                                table=t_name,
                                name=c_item,
                                type_family="unknown",
                            )
                            parsed_cols[c_spec.norm_name] = c_spec
                        elif isinstance(c_item, dict):
                            c_name = c_item.get("name") or c_item.get("column_name")
                            if not c_name:
                                continue
                            raw_type = c_item.get("type") or c_item.get("data_type") or "VARCHAR(255)"
                            c_spec = ColumnSpec(
                                table=t_name,
                                name=c_name,
                                type_family=infer_type_family(raw_type),
                                data_type=raw_type,
                                nullable=bool(c_item.get("nullable", True)),
                                is_primary_key=bool(
                                    c_item.get("is_primary_key", False)
                                    or c_item.get("is_primary", False)
                                    or c_item.get("primary_key", False)
                                    or c_item.get("pk", False)
                                ),
                                is_unique=bool(c_item.get("is_unique", False) or c_item.get("unique", False)),
                                is_sensitive=bool(c_item.get("is_sensitive", False)),
                                comment=c_item.get("comment") or c_item.get("column_comment"),
                                default=c_item.get("default", c_item.get("column_default")),
                            )
                            parsed_cols[c_spec.norm_name] = c_spec

                # Promote table-level primary_key[] onto column specs when present.
                if isinstance(t_info, dict):
                    for pk_name in t_info.get("primary_key") or []:
                        pk_norm = str(pk_name or "").strip().lower()
                        if pk_norm and pk_norm in parsed_cols:
                            parsed_cols[pk_norm].is_primary_key = True

                parsed_tables[norm_t] = TableSpec(
                    name=t_name,
                    columns=parsed_cols,
                    comment=(
                        t_info.get("comment") or t_info.get("table_comment")
                        if isinstance(t_info, dict)
                        else None
                    ),
                )

        fk_data = data.get("foreign_keys", [])
        parsed_fks: List[ForeignKeySpec] = []
        if isinstance(fk_data, list):
            for fk in fk_data:
                if isinstance(fk, dict) and "left_table" in fk and "right_table" in fk:
                    l_cols = fk.get("left_columns") or [fk.get("left_column")]
                    r_cols = fk.get("right_columns") or [fk.get("right_column")]
                    parsed_fks.append(
                        ForeignKeySpec(
                            constraint_name=fk.get("constraint_name"),
                            left_table=fk["left_table"],
                            left_columns=[c for c in l_cols if c],
                            right_table=fk["right_table"],
                            right_columns=[c for c in r_cols if c],
                        )
                    )

        return cls(dialect=resolved_dialect, tables=parsed_tables, foreign_keys=parsed_fks)

    def add_foreign_keys(self, fk_list: List[Dict[str, Any]]) -> None:
        """Inject DDL FK definitions directly into SchemaCatalog.foreign_keys."""
        if not isinstance(fk_list, list):
            return
        existing_pairs = {
            (
                fk.left_table.lower(),
                tuple(c.lower() for c in fk.left_columns),
                fk.right_table.lower(),
                tuple(c.lower() for c in fk.right_columns),
            )
            for fk in self.foreign_keys
        }

        for fk in fk_list:
            if not isinstance(fk, dict):
                continue
            lt = fk.get("left_table") or fk.get("table") or fk.get("tablename")
            rt = fk.get("right_table") or fk.get("ref_table")
            l_cols = fk.get("left_columns") or ([fk.get("column")] if fk.get("column") else [fk.get("left_column")] if fk.get("left_column") else [])
            r_cols = fk.get("right_columns") or ([fk.get("ref_column")] if fk.get("ref_column") else [fk.get("right_column")] if fk.get("right_column") else [])

            if lt and rt and l_cols and r_cols:
                l_cols_str = [str(c) for c in l_cols if c]
                r_cols_str = [str(c) for c in r_cols if c]
                if not l_cols_str or not r_cols_str:
                    continue
                pair_key = (
                    str(lt).lower(),
                    tuple(c.lower() for c in l_cols_str),
                    str(rt).lower(),
                    tuple(c.lower() for c in r_cols_str),
                )
                if pair_key not in existing_pairs:
                    existing_pairs.add(pair_key)
                    self.foreign_keys.append(
                        ForeignKeySpec(
                            constraint_name=fk.get("constraint_name"),
                            left_table=str(lt),
                            left_columns=l_cols_str,
                            right_table=str(rt),
                            right_columns=r_cols_str,
                        )
                    )

    def has_table(self, table_name: str) -> bool:
        return self._resolve_table_key(table_name) is not None

    def get_table(self, table_name: str) -> Optional[TableSpec]:
        key = self._resolve_table_key(table_name)
        return self.tables.get(key) if key is not None else None

    def _resolve_table_key(self, table_name: str) -> Optional[str]:
        qualified = _qualified_ident(table_name)
        if qualified in self.tables:
            return qualified
        bare = _bare_ident(table_name)
        matches = [
            key for key, table in self.tables.items()
            if _bare_ident(table.name) == bare
        ]
        return matches[0] if bare and len(matches) == 1 else None

    def require_table(self, table_name: str) -> TableSpec:
        tbl = self.get_table(table_name)
        if not tbl:
            raise KeyError(f"Table '{table_name}' does not exist in schema catalog")
        return tbl

    def has_endpoint(self, table_name: str, column_name: str) -> bool:
        tbl = self.get_table(table_name)
        if not tbl:
            return False
        return tbl.get_column(column_name) is not None

    def require_column(self, table_name: str, column_name: str) -> ColumnSpec:
        tbl = self.require_table(table_name)
        col = tbl.get_column(column_name)
        if not col:
            raise KeyError(f"Column '{column_name}' does not exist in catalog table '{table_name}'")
        return col

    def render_ddl_for_agents(self) -> str:
        """Render ALL catalog tables as DDL string for agent consumption."""
        return self._render_ddl(self.tables.values())

    def render_tables_ddl(self, table_names: set) -> str:
        """Render DDL for ONLY the given set of table names."""
        matching = []
        seen = set()
        for table_name in table_names:
            key = self._resolve_table_key(table_name)
            if key is not None and key not in seen:
                seen.add(key)
                matching.append(self.tables[key])
        return self._render_ddl(matching)

    def _render_ddl(self, specs: List) -> str:
        ddl_lines: List[str] = []
        is_mongo = str(self.dialect or "").lower() == "mongodb"
        for t_spec in specs:
            entity = "COLLECTION" if is_mongo else "TABLE"
            ddl_lines.append(f"-- MongoDB {entity.lower()}: {t_spec.name}" if is_mongo else "")
            if is_mongo and ddl_lines[-1] == "":
                ddl_lines.pop()
            ddl_lines.append(f"CREATE TABLE `{t_spec.name}` (")
            col_defs: List[str] = []
            pks: List[str] = []

            for c_spec in t_spec.columns.values():
                null_str = "" if c_spec.nullable else " NOT NULL"
                data_type = c_spec.data_type or "VARCHAR(255)"
                col_defs.append(f"  `{c_spec.name}` {data_type}{null_str}")
                if c_spec.is_primary_key:
                    pks.append(f"`{c_spec.name}`")

            if pks:
                col_defs.append(f"  PRIMARY KEY ({', '.join(pks)})")

            if not is_mongo:
                for fk in self.foreign_keys:
                    if fk.left_table.lower() != t_spec.name.lower():
                        continue
                    if not fk.left_columns or not fk.right_columns:
                        continue
                    lcols = ", ".join(f"`{c}`" for c in fk.left_columns)
                    rcols = ", ".join(f"`{c}`" for c in fk.right_columns)
                    cname = fk.constraint_name or f"fk_{t_spec.name}_{fk.left_columns[0]}"
                    col_defs.append(
                        f"  CONSTRAINT `{cname}` FOREIGN KEY ({lcols}) "
                        f"REFERENCES `{fk.right_table}` ({rcols})"
                    )

            if not col_defs:
                col_defs.append("  `_id` VARCHAR(24) NOT NULL")
                col_defs.append("  PRIMARY KEY (`_id`)")

            ddl_lines.append(",\n".join(col_defs))
            ddl_lines.append(");\n")
        return "\n".join(ddl_lines)
