from __future__ import annotations

import json
import re
from typing import Any, Dict, List, Optional, Sequence, Tuple
from urllib.parse import urlparse

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from models import Connection
from services.runtime_settings import get_tres_proxy_user_ids, get_tres_runtime_config
from utils.encryption import decrypt_password


PROXY_CONNECTION_USERNAME = "__remote_proxy__"
TRES_PROXY_RETRY_MESSAGE = (
    "Connection failed. "
    "Please retry after some time."
)

_DATABASE_NAME_RE = re.compile(r"--\s*Database:\s*`([^`]+)`", re.IGNORECASE)
_CREATE_TABLE_RE = re.compile(
    r"CREATE TABLE\s+`(?P<table_name>[^`]+)`\s*\((?P<body>.*?)\)\s*(?P<tail>ENGINE=.*?);",
    re.IGNORECASE | re.DOTALL,
)
_TABLE_COMMENT_RE = re.compile(r"COMMENT\s*=\s*'((?:\\'|''|[^'])*)'", re.IGNORECASE)
_COLUMN_COMMENT_RE = re.compile(r"\bCOMMENT\s+'((?:\\'|''|[^'])*)'", re.IGNORECASE)
_COLUMN_DEFAULT_RE = re.compile(
    r"\bDEFAULT\s+(.+?)(?=(?:\s+COMMENT\b|\s+COLLATE\b|\s+CHARACTER SET\b|\s+AUTO_INCREMENT\b|\s+PRIMARY\b|\s+UNIQUE\b|\s+REFERENCES\b|\s+CHECK\b|\s+GENERATED\b|\s+INVISIBLE\b|$))",
    re.IGNORECASE,
)
_COLUMN_STOP_MARKERS = (
    " NOT NULL",
    " NULL",
    " DEFAULT ",
    " COMMENT ",
    " COLLATE ",
    " CHARACTER SET ",
    " AUTO_INCREMENT",
    " PRIMARY KEY",
    " UNIQUE KEY",
    " REFERENCES ",
    " CHECK ",
    " GENERATED ",
    " INVISIBLE",
)
_FK_CONSTRAINT_RE = re.compile(
    r"(?:CONSTRAINT\s+`(?P<name>[^`]+)`\s+)?"
    r"FOREIGN KEY\s*\((?P<cols>[^)]+)\)\s*"
    r"REFERENCES\s+`(?P<ref_table>[^`]+)`\s*\((?P<ref_cols>[^)]+)\)",
    re.IGNORECASE,
)


def _split_mysql_ident_list(raw: str) -> List[str]:
    return [part.strip().strip("`").strip() for part in (raw or "").split(",") if part.strip()]


def _parse_mysql_foreign_keys(table_name: str, table_body: str) -> List[Dict[str, Any]]:
    foreign_keys: List[Dict[str, Any]] = []
    for match in _FK_CONSTRAINT_RE.finditer(table_body or ""):
        left_columns = _split_mysql_ident_list(match.group("cols"))
        right_columns = _split_mysql_ident_list(match.group("ref_cols"))
        right_table = (match.group("ref_table") or "").strip()
        if not left_columns or not right_columns or not right_table:
            continue
        if len(left_columns) != len(right_columns):
            continue
        fk: Dict[str, Any] = {
            "constraint_name": (match.group("name") or "").strip() or None,
            "left_table": table_name,
            "left_columns": left_columns,
            "right_table": right_table,
            "right_columns": right_columns,
        }
        if len(left_columns) == 1:
            fk["column"] = left_columns[0]
            fk["ref_table"] = right_table
            fk["ref_column"] = right_columns[0]
        foreign_keys.append(fk)
    return foreign_keys


def _group_proxy_fk_rows(rows: List[Dict[str, Any]]) -> Dict[str, List[Dict[str, Any]]]:
    constraints: Dict[Tuple[str, str], Dict[str, Any]] = {}
    for row in rows:
        left_table = str(_row_value(row, "left_table", "TABLE_NAME") or "").strip()
        right_table = str(
            _row_value(row, "right_table", "REFERENCED_TABLE_NAME") or ""
        ).strip()
        left_column = str(
            _row_value(row, "left_column", "COLUMN_NAME") or ""
        ).strip()
        right_column = str(
            _row_value(row, "right_column", "REFERENCED_COLUMN_NAME") or ""
        ).strip()
        if not (left_table and right_table and left_column and right_column):
            continue
        constraint_name = str(
            _row_value(row, "constraint_name", "CONSTRAINT_NAME") or ""
        ).strip() or None
        key = (
            left_table,
            constraint_name or f"{left_table}:{left_column}->{right_table}:{right_column}",
        )
        entry = constraints.setdefault(
            key,
            {
                "constraint_name": constraint_name,
                "left_table": left_table,
                "left_columns": [],
                "right_table": right_table,
                "right_columns": [],
            },
        )
        if left_column not in entry["left_columns"]:
            entry["left_columns"].append(left_column)
        if right_column not in entry["right_columns"]:
            entry["right_columns"].append(right_column)

    by_table: Dict[str, List[Dict[str, Any]]] = {}
    for fk in constraints.values():
        if len(fk["left_columns"]) == 1 and len(fk["right_columns"]) == 1:
            fk["column"] = fk["left_columns"][0]
            fk["ref_table"] = fk["right_table"]
            fk["ref_column"] = fk["right_columns"][0]
        by_table.setdefault(fk["left_table"], []).append(fk)
    return by_table


class TresProxyError(RuntimeError):
    """Raised when the remote Tres proxy cannot serve a query reliably."""

    def __init__(
        self,
        message: str,
        *,
        user_message: str = TRES_PROXY_RETRY_MESSAGE,
    ):
        super().__init__(message)
        self.user_message = user_message


def normalize_proxy_api_url(url: str) -> str:
    return (url or "").strip()


def is_proxy_api_url(url: str) -> bool:
    normalized = normalize_proxy_api_url(url)
    return normalized.lower().startswith(("http://", "https://"))


def infer_proxy_port_from_url(url: str) -> int:
    parsed = urlparse(normalize_proxy_api_url(url))
    if parsed.port:
        return parsed.port
    if parsed.scheme.lower() == "https":
        return 443
    return 80


def is_remote_query_proxy_connection(connection: Any) -> bool:
    host = normalize_proxy_api_url(getattr(connection, "host", ""))
    return is_proxy_api_url(host)


def _tres_proxy_enabled() -> bool:
    config = get_tres_runtime_config()
    return bool(config["api_url"] and config["bearer_token"] and get_tres_proxy_user_ids())


def get_effective_proxy_api_url(connection: Any) -> str:
    env_url = normalize_proxy_api_url(get_tres_runtime_config()["api_url"])
    if is_proxy_api_url(env_url):
        return env_url
    return normalize_proxy_api_url(getattr(connection, "host", ""))


def is_tres_proxy_user(user: Any) -> bool:
    if not _tres_proxy_enabled():
        return False

    user_id = getattr(user, "id", None)
    try:
        return int(user_id) in get_tres_proxy_user_ids()
    except (TypeError, ValueError):
        return False


def get_tres_proxy_connection_payload(
    *,
    database_name: Optional[str] = None,
    username: Optional[str] = None,
) -> Dict[str, Any]:
    if not _tres_proxy_enabled():
        raise ValueError("Tres proxy environment is not configured.")

    runtime_config = get_tres_runtime_config()
    api_url = normalize_proxy_api_url(runtime_config["api_url"])
    if not is_proxy_api_url(api_url):
        raise ValueError("TRES_PROXY_API_URL must be a valid http/https URL.")

    resolved_database = (database_name or "").strip() or runtime_config["default_database"]
    resolved_username = (username or "").strip() or PROXY_CONNECTION_USERNAME
    return {
        "type": "mysql",
        "host": api_url,
        "port": str(infer_proxy_port_from_url(api_url)),
        "database": resolved_database,
        "username": resolved_username,
        "password": runtime_config["bearer_token"],
    }


async def resolve_user_tres_proxy_connection(
    db: AsyncSession,
    user: Any,
) -> Optional[Connection]:
    if not is_tres_proxy_user(user):
        return None

    result = await db.execute(
        select(Connection)
        .where(
            Connection.user_id == getattr(user, "id", None),
            Connection.is_deleted == 0,
        )
        .order_by(Connection.id.desc())
    )
    connections = result.scalars().all()
    for connection in connections:
        if is_remote_query_proxy_connection(connection):
            return connection
    return None


def extract_database_name_from_schema_sql(schema_sql: str) -> Optional[str]:
    match = _DATABASE_NAME_RE.search(schema_sql or "")
    if match:
        return match.group(1).strip() or None
    return None


def _clean_sql_string(value: Optional[str]) -> Optional[str]:
    if value is None:
        return None
    cleaned = value.strip().rstrip(",")
    if not cleaned:
        return None
    return cleaned.replace("\\'", "'").replace("''", "'")


def _parse_mysql_column_line(line: str) -> Optional[Dict[str, Any]]:
    raw = (line or "").strip().rstrip(",")
    if not raw.startswith("`"):
        return None

    name_end = raw.find("`", 1)
    if name_end <= 1:
        return None

    column_name = raw[1:name_end].strip()
    remainder = raw[name_end + 1 :].strip()
    if not remainder:
        return None

    remainder_upper = f" {remainder.upper()}"
    split_indexes = [
        remainder_upper.find(marker)
        for marker in _COLUMN_STOP_MARKERS
        if remainder_upper.find(marker) != -1
    ]
    split_at = min(split_indexes) - 1 if split_indexes else len(remainder)
    column_type = remainder[:split_at].strip().rstrip(",")
    attributes = remainder[split_at:].strip() if split_at < len(remainder) else ""

    comment_match = _COLUMN_COMMENT_RE.search(attributes)
    default_match = _COLUMN_DEFAULT_RE.search(attributes)

    return {
        "name": column_name,
        "type": column_type,
        "nullable": "NOT NULL" not in attributes.upper(),
        "default": _clean_sql_string(default_match.group(1)) if default_match else None,
        "comment": _clean_sql_string(comment_match.group(1)) if comment_match else None,
    }


def format_table_schema_text(entry: Dict[str, Any]) -> str:
    table_name = str(entry.get("table_name") or "unknown_table")
    schema_info = entry.get("schema_info") or {}
    table_comment = entry.get("table_comment")
    columns = schema_info.get("columns") or []

    lines = [f"CREATE TABLE `{table_name}` ("]
    rendered_columns: List[str] = []
    for column in columns:
        nullable_text = "NULL" if column.get("nullable") else "NOT NULL"
        default = column.get("default")
        default_text = f" DEFAULT {default}" if default is not None else ""
        comment = column.get("comment")
        escaped_comment = str(comment).replace("'", "\\'") if comment else ""
        comment_text = f" COMMENT '{escaped_comment}'" if comment else ""
        rendered_columns.append(
            f"  `{column.get('name')}` {column.get('type')} {nullable_text}{default_text}{comment_text}"
        )

    if rendered_columns:
        for index, rendered in enumerate(rendered_columns):
            suffix = "," if index < len(rendered_columns) - 1 else ""
            lines.append(f"{rendered}{suffix}")
    lines.append(")")
    if table_comment:
        escaped_table_comment = str(table_comment).replace("'", "\\'")
        lines[-1] += f" COMMENT='{escaped_table_comment}'"
    lines.append(";")
    return "\n".join(lines)


def parse_mysql_schema_dump(
    schema_sql: str,
    *,
    database_name: Optional[str] = None,
) -> Tuple[str, List[Dict[str, Any]]]:
    sql_text = schema_sql or ""
    resolved_database_name = (
        (database_name or "").strip()
        or extract_database_name_from_schema_sql(sql_text)
        or "schema_proxy"
    )

    tables: List[Dict[str, Any]] = []
    for match in _CREATE_TABLE_RE.finditer(sql_text):
        table_name = match.group("table_name").strip()
        table_body = match.group("body") or ""
        table_tail = match.group("tail") or ""
        table_comment_match = _TABLE_COMMENT_RE.search(table_tail)
        table_comment = (
            _clean_sql_string(table_comment_match.group(1))
            if table_comment_match
            else None
        )

        columns: List[Dict[str, Any]] = []
        for line in table_body.splitlines():
            column = _parse_mysql_column_line(line)
            if column:
                columns.append(column)

        foreign_keys = _parse_mysql_foreign_keys(table_name, table_body)

        tables.append(
            {
                "database_name": resolved_database_name,
                "schema_name": resolved_database_name,
                "table_name": table_name,
                "table_comment": table_comment,
                "schema_info": {
                    "database_name": resolved_database_name,
                    "schema_name": resolved_database_name,
                    "table_name": table_name,
                    "table_comment": table_comment,
                    "columns": columns,
                    "foreign_keys": foreign_keys,
                    "source_type": "mysql_proxy_schema",
                },
            }
        )

    if not tables:
        raise ValueError("No CREATE TABLE statements were found in the uploaded schema file.")

    return resolved_database_name, sorted(
        tables,
        key=lambda entry: (
            str(entry.get("schema_name") or ""),
            str(entry.get("table_name") or ""),
        ),
    )


class SchemaOnlyDatabaseAdapter:
    def __init__(self, *, dialect: str, tables: Sequence[Dict[str, Any]]):
        self.dialect = dialect
        self._tables_by_name = {
            str(entry.get("table_name")): entry
            for entry in tables
            if entry.get("table_name")
        }

    def get_usable_table_names(self) -> List[str]:
        return sorted(self._tables_by_name.keys())

    def get_table_info(self, table_names: Optional[Sequence[str]] = None) -> str:
        requested_names = (
            [name for name in table_names if name in self._tables_by_name]
            if table_names
            else self.get_usable_table_names()
        )
        return "\n\n".join(
            format_table_schema_text(self._tables_by_name[table_name])
            for table_name in requested_names
        )


def _normalize_result_rows(rows: Sequence[Any]) -> List[Dict[str, Any]]:
    normalized: List[Dict[str, Any]] = []
    for row in rows:
        if isinstance(row, dict):
            normalized.append(dict(row))
        else:
            normalized.append({"value": row})
    return normalized


def _extract_result_rows(payload: Any) -> List[Dict[str, Any]]:
    if isinstance(payload, list):
        return _normalize_result_rows(payload)

    if not isinstance(payload, dict):
        raise TresProxyError("Proxy API returned an unsupported response format.")

    for key in ("data", "rows", "result", "results"):
        value = payload.get(key)
        if isinstance(value, list):
            return _normalize_result_rows(value)
        if isinstance(value, dict):
            nested = _extract_result_rows(value)
            if nested or value in ({}, {"rows": []}, {"data": []}):
                return nested

    if payload.get("success") is False:
        raise TresProxyError(
            str(payload.get("message") or payload.get("detail") or "Proxy query failed.")
        )

    return []


def _preview_text(value: Any, limit: int = 500) -> str:
    try:
        if isinstance(value, (dict, list)):
            rendered = json.dumps(value, default=str)
        else:
            rendered = str(value)
    except Exception:
        rendered = repr(value)
    rendered = " ".join(rendered.split())
    if len(rendered) > limit:
        return rendered[:limit] + "...<truncated>"
    return rendered


def _row_value(row: Dict[str, Any], *keys: str) -> Any:
    for key in keys:
        if key in row:
            return row.get(key)
    lowered = {str(k).lower(): v for k, v in row.items()}
    for key in keys:
        lowered_key = key.lower()
        if lowered_key in lowered:
            return lowered[lowered_key]
    return None


def _normalize_proxy_schema_rows(
    connection: Any,
    rows: Sequence[Dict[str, Any]],
) -> List[Dict[str, Any]]:
    grouped: Dict[Tuple[str, str], Dict[str, Any]] = {}

    for row in rows:
        schema_name = _row_value(row, "schema_name", "TABLE_SCHEMA")
        table_name = _row_value(row, "table_name", "TABLE_NAME")
        if not table_name:
            continue

        table_name = str(table_name).strip()
        if not table_name:
            continue

        group_key = (str(schema_name or ""), table_name)
        entry = grouped.setdefault(
            group_key,
            {
                "database_name": getattr(connection, "database", None),
                "schema_name": schema_name,
                "table_name": table_name,
                "table_comment": _row_value(row, "table_comment", "TABLE_COMMENT"),
                "schema_info": {
                    "database_name": getattr(connection, "database", None),
                    "schema_name": schema_name,
                    "table_name": table_name,
                    "table_comment": _row_value(row, "table_comment", "TABLE_COMMENT"),
                    "columns": [],
                    "foreign_keys": [],
                    "source_type": "mysql_proxy_api",
                },
            },
        )

        entry["schema_info"]["columns"].append(
            {
                "name": _row_value(row, "column_name", "COLUMN_NAME"),
                "type": _row_value(row, "data_type", "DATA_TYPE"),
                "nullable": str(_row_value(row, "is_nullable", "IS_NULLABLE") or "").upper() == "YES",
                "default": _row_value(row, "column_default", "COLUMN_DEFAULT"),
                "comment": _row_value(row, "column_comment", "COLUMN_COMMENT"),
            }
        )

    return sorted(
        grouped.values(),
        key=lambda entry: (
            str(entry.get("schema_name") or ""),
            str(entry.get("table_name") or ""),
        ),
    )


async def _post_remote_proxy_query(
    connection: Any,
    sql_query: str,
    *,
    timeout_seconds: float,
) -> List[Dict[str, Any]]:
    import httpx

    api_url = get_effective_proxy_api_url(connection)
    if not api_url:
        raise TresProxyError("Proxy API URL is missing on this connection.")

    bearer_token = decrypt_password(getattr(connection, "encrypted_password", ""))
    headers = {
        "Authorization": f"Bearer {bearer_token}",
        "Content-Type": "application/json",
        "Accept": "application/json",
    }
    payload = {"query": sql_query}

    query_preview = " ".join((sql_query or "").split())
    print(
        f"[TRES_PROXY] outbound proxy API request "
        f"connection_id={getattr(connection, 'id', None)} url={api_url} "
        f"query_preview={query_preview[:180]!r}"
    )

    try:
        async with httpx.AsyncClient(
            timeout=timeout_seconds,
            follow_redirects=True,
        ) as client:
            response = await client.post(api_url, json=payload, headers=headers)
            response_text = response.text
            print(
                f"[TRES_PROXY] proxy API response "
                f"connection_id={getattr(connection, 'id', None)} status_code={response.status_code} "
                f"content_type={response.headers.get('content-type', '')!r}"
            )
            if response.is_error:
                print(
                    f"[TRES_PROXY] proxy API error body "
                    f"connection_id={getattr(connection, 'id', None)} "
                    f"body_redacted=true"
                )
            try:
                response.raise_for_status()
            except httpx.HTTPStatusError as exc:
                raise TresProxyError(
                    f"Proxy API returned HTTP {response.status_code}."
                ) from exc
            try:
                parsed = response.json()
            except ValueError as exc:
                print(
                    f"[TRES_PROXY] proxy API non-JSON response "
                    f"connection_id={getattr(connection, 'id', None)} "
                    f"body_redacted=true"
                )
                raise TresProxyError(
                    "Proxy API returned a non-JSON response."
                ) from exc
        rows = _extract_result_rows(parsed)
    except httpx.RequestError as exc:
        raise TresProxyError(
            f"Proxy API request failed: {_preview_text(exc)}"
        ) from exc
    except TresProxyError:
        raise
    except Exception as exc:
        raise TresProxyError(
            f"Unexpected proxy execution failure: {_preview_text(exc)}"
        ) from exc
    print(
        f"[TRES_PROXY] parsed proxy response rows "
        f"connection_id={getattr(connection, 'id', None)} row_count={len(rows)}"
    )
    return rows


async def execute_remote_query(connection: Any, sql_query: str) -> List[Dict[str, Any]]:
    return await _post_remote_proxy_query(
        connection,
        sql_query,
        timeout_seconds=90.0,
    )


async def probe_remote_proxy_connection(
    connection: Any,
    *,
    timeout_seconds: Optional[float] = None,
) -> None:
    """
    Lightweight connectivity check against the TRES/proxy API.

    Raises TresProxyError when the proxy cannot serve a trivial query.
    """
    from config.settings import CHART_REFRESH_PROXY_PROBE_TIMEOUT_SECONDS

    await _post_remote_proxy_query(
        connection,
        "SELECT 1 AS ok",
        timeout_seconds=(
            float(timeout_seconds)
            if timeout_seconds is not None
            else float(CHART_REFRESH_PROXY_PROBE_TIMEOUT_SECONDS)
        ),
    )


async def fetch_remote_schema_metadata(connection: Any) -> List[Dict[str, Any]]:
    runtime_config = get_tres_runtime_config()
    database_name = (getattr(connection, "database", None) or runtime_config["default_database"] or "").strip()
    if not database_name:
        raise TresProxyError("Proxy database name is missing for schema refresh.")

    safe_database_name = database_name.replace("'", "''")
    tables_query = f"""
    SELECT
        TABLE_SCHEMA AS schema_name,
        TABLE_NAME AS table_name,
        NULLIF(TABLE_COMMENT, '') AS table_comment
    FROM information_schema.TABLES
    WHERE TABLE_SCHEMA = '{safe_database_name}'
    ORDER BY TABLE_NAME
    """

    table_rows = await execute_remote_query(connection, tables_query)
    if not table_rows:
        raise TresProxyError(
            f"Proxy schema refresh returned no tables for database '{database_name}'."
        )

    all_column_rows: List[Dict[str, Any]] = []
    for table_row in table_rows:
        table_name = str(_row_value(table_row, "table_name", "TABLE_NAME") or "").strip()
        if not table_name:
            continue

        safe_table_name = table_name.replace("'", "''")
        table_comment = _row_value(table_row, "table_comment", "TABLE_COMMENT")
        columns_query = f"""
        SELECT
            TABLE_SCHEMA AS schema_name,
            TABLE_NAME AS table_name,
            COLUMN_NAME AS column_name,
            DATA_TYPE AS data_type,
            IS_NULLABLE AS is_nullable,
            COLUMN_DEFAULT AS column_default,
            NULLIF(COLUMN_COMMENT, '') AS column_comment
        FROM information_schema.COLUMNS
        WHERE TABLE_SCHEMA = '{safe_database_name}'
          AND TABLE_NAME = '{safe_table_name}'
        ORDER BY ORDINAL_POSITION
        """

        column_rows = await execute_remote_query(connection, columns_query)
        for column_row in column_rows:
            row_copy = dict(column_row)
            if "table_comment" not in row_copy:
                row_copy["table_comment"] = table_comment
            all_column_rows.append(row_copy)

    normalized = _normalize_proxy_schema_rows(connection, all_column_rows)
    if not normalized:
        raise TresProxyError(
            f"Proxy schema refresh returned no tables for database '{database_name}'."
        )

    fk_query = f"""
    SELECT
        CONSTRAINT_NAME AS constraint_name,
        TABLE_NAME AS left_table,
        COLUMN_NAME AS left_column,
        REFERENCED_TABLE_NAME AS right_table,
        REFERENCED_COLUMN_NAME AS right_column
    FROM information_schema.KEY_COLUMN_USAGE
    WHERE TABLE_SCHEMA = '{safe_database_name}'
      AND REFERENCED_TABLE_NAME IS NOT NULL
    ORDER BY CONSTRAINT_NAME, ORDINAL_POSITION
    """
    try:
        fk_rows = await execute_remote_query(connection, fk_query)
        fks_by_table = _group_proxy_fk_rows(fk_rows or [])
        for entry in normalized:
            table_name = str(entry.get("table_name") or "")
            schema_info = entry.get("schema_info")
            if isinstance(schema_info, dict):
                schema_info["foreign_keys"] = list(fks_by_table.get(table_name, []))
    except Exception:
        # Columns succeeded; keep FK empty rather than failing full inspect.
        for entry in normalized:
            schema_info = entry.get("schema_info")
            if isinstance(schema_info, dict):
                schema_info.setdefault("foreign_keys", [])

    return normalized
