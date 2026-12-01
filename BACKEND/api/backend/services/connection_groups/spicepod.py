"""Generate Spice spicepod.yaml content from a connection group."""

from __future__ import annotations

import logging
import re
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

import yaml

from models import Connection, ConnectionGroup
from utils.encryption import decrypt_password

_log = logging.getLogger("services.connection_groups.spicepod")

_SUPPORTED_ENGINES = {"mysql", "postgresql", "postgres", "mongodb"}
_IDENT_RE = re.compile(r"[^a-zA-Z0-9_]+")


def spice_dataset_name(connection_id: int, table: str) -> str:
    """Stable Spice dataset / SQL table name for a member table."""
    safe = _IDENT_RE.sub("_", (table or "").strip()).strip("_").lower() or "table"
    return f"c{int(connection_id)}_{safe}"


def _env_pass_key(connection_id: int) -> str:
    return f"SPICE_CONN_{int(connection_id)}_PASS"


def _mysql_sslmode(ssl_mode: Optional[str]) -> str:
    """Map Proactive ssl_mode → Spice mysql_sslmode."""
    mode = (ssl_mode or "prefer").strip().lower()
    if mode in {"disable", "disabled", "false", "0"}:
        return "disabled"
    if mode in {"prefer", "preferred", "allow"}:
        return "preferred"
    # require / verify-ca / verify-full → Spice required (default)
    return "required"


def _mongo_sslmode(
    host: str,
    original_host: str,
    ssl_mode: Optional[str],
) -> str:
    """Map Proactive ssl_mode → Spice mongodb_sslmode.

    Connection.ssl_mode defaults to ``prefer``, which must not enable TLS on
    local Docker Mongo. Atlas / ``mongodb+srv`` hosts require TLS.
    """
    mode = (ssl_mode or "").strip().lower()
    if mode in {"disable", "disabled", "false", "0"}:
        return "disabled"
    if mode in {"require", "required", "verify-ca", "verify-full"}:
        return "required"
    raw = (original_host or "").strip().lower()
    h = (host or "").strip().lower()
    if raw.startswith("mongodb+srv://") or "mongodb.net" in h or "mongodb.net" in raw:
        return "required"
    return "disabled"


def _connector_host_map() -> Dict[str, str]:
    """Parse SPICE_CONNECTOR_HOST_MAP (src:dst,src:dst)."""
    try:
        from config import settings

        raw = (getattr(settings, "SPICE_CONNECTOR_HOST_MAP", None) or "").strip()
    except Exception:
        raw = "127.0.0.1:host.docker.internal,localhost:host.docker.internal"
    out: Dict[str, str] = {}
    for part in raw.split(","):
        part = part.strip()
        if not part or ":" not in part:
            continue
        src, _, dst = part.partition(":")
        src, dst = src.strip().lower(), dst.strip()
        if src and dst:
            out[src] = dst
    return out


def rewrite_connector_host(host: str) -> str:
    """Map API/Docker hosts → hosts reachable from the Spice process."""
    h = (host or "localhost").strip()
    if not h:
        return "localhost"
    if h.startswith("mongodb://") or h.startswith("mongodb+srv://"):
        from core.mongo_uri import split_mongo_host

        parsed = split_mongo_host(h)
        h = parsed.host or h
    mapped = _connector_host_map().get(h.lower())
    return mapped if mapped else h


def _pass_secret_ref(password_env_key: str) -> str:
    """Reference secret via env secret-store (loads .env), not process-only ${env:}."""
    return f"${{secrets:{password_env_key}}}"


def _dataset_for_table(
    conn: Connection,
    table: str,
    *,
    password_env_key: str,
) -> Dict[str, Any]:
    engine = str(conn.type or "").lower()
    name = spice_dataset_name(int(conn.id), table)
    original_host = conn.host or "localhost"
    raw_host = original_host
    port = int(conn.port or 0) or (27017 if engine == "mongodb" else 3306)
    database = (conn.database or "").strip()
    user = (conn.username or "").strip()
    if engine == "mongodb":
        from core.mongo_uri import split_mongo_host

        parts = split_mongo_host(raw_host)
        raw_host = parts.host or raw_host
        if parts.port:
            port = int(parts.port)
        if parts.database and not database:
            database = parts.database
        if parts.username and not user:
            user = parts.username
    host = rewrite_connector_host(raw_host)
    pass_ref = _pass_secret_ref(password_env_key)

    if engine in {"mysql"}:
        from_ref = f"mysql:{database}.{table}" if database else f"mysql:{table}"
        params: Dict[str, Any] = {
            "mysql_host": host,
            "mysql_tcp_port": str(port),
            "mysql_db": database,
            "mysql_user": user,
            "mysql_pass": pass_ref,
            "mysql_sslmode": _mysql_sslmode(getattr(conn, "ssl_mode", None)),
        }
        return {"from": from_ref, "name": name, "params": params}

    if engine in {"postgresql", "postgres"}:
        schema = (getattr(conn, "schema_name", None) or "public").strip() or "public"
        from_ref = f"postgres:{schema}.{table}"
        params = {
            "pg_host": host,
            "pg_port": str(port or 5432),
            "pg_db": database,
            "pg_user": user,
            "pg_pass": pass_ref,
        }
        return {"from": from_ref, "name": name, "params": params}

    if engine == "mongodb":
        params = {
            "mongodb_host": host,
            "mongodb_port": str(port or 27017),
            "mongodb_db": database,
            "mongodb_user": user,
            "mongodb_pass": pass_ref,
            "mongodb_auth_source": "admin",
            "mongodb_sslmode": _mongo_sslmode(
                host, original_host, getattr(conn, "ssl_mode", None)
            ),
            "mongodb_unnest_depth": 1,
        }
        return {"from": f"mongodb:{table}", "name": name, "params": params}

    raise ValueError(f"Unsupported engine for Spice spicepod: {engine}")


def _tables_for_connection(
    conn: Connection,
    schema_card: Optional[Dict[str, Any]],
) -> List[str]:
    """Prefer schema-card tables; fall back to empty (caller must supply)."""
    if not schema_card:
        return []
    for member in schema_card.get("members") or []:
        if int(member.get("connection_id") or 0) != int(conn.id):
            continue
        tables = member.get("tables") or {}
        if isinstance(tables, dict):
            return sorted(str(t) for t in tables.keys())
        if isinstance(tables, list):
            return sorted(str(t) for t in tables)
    return []


def build_spicepod_document(
    group: ConnectionGroup,
    connections: Sequence[Connection],
    *,
    schema_card: Optional[Dict[str, Any]] = None,
    table_map: Optional[Dict[int, Sequence[str]]] = None,
) -> Tuple[Dict[str, Any], Dict[str, str], List[Dict[str, Any]]]:
    """
    Build spicepod dict + env password map + dataset catalog.

    Returns:
      spicepod: YAML-serializable spicepod document
      env_secrets: {SPICE_CONN_<id>_PASS: plaintext password}
      catalog: [{connection_id, engine, table, spice_name}, ...]
    """
    datasets: List[Dict[str, Any]] = []
    env_secrets: Dict[str, str] = {}
    catalog: List[Dict[str, Any]] = []

    for conn in connections:
        engine = str(conn.type or "").lower()
        if engine not in _SUPPORTED_ENGINES:
            _log.warning(
                "[spicepod] skip connection_id=%s unsupported type=%s",
                getattr(conn, "id", None),
                engine,
            )
            continue

        tables: List[str] = []
        if table_map and int(conn.id) in table_map:
            tables = [str(t) for t in table_map[int(conn.id)]]
        else:
            tables = _tables_for_connection(conn, schema_card)

        if not tables:
            _log.warning(
                "[spicepod] connection_id=%s has no tables in schema card; skipped",
                conn.id,
            )
            continue

        pass_key = _env_pass_key(int(conn.id))
        try:
            env_secrets[pass_key] = decrypt_password(conn.encrypted_password)
        except Exception as exc:
            _log.error("[spicepod] decrypt failed connection_id=%s: %s", conn.id, exc)
            raise

        for table in tables:
            ds = _dataset_for_table(conn, table, password_env_key=pass_key)
            datasets.append(ds)
            catalog.append(
                {
                    "connection_id": int(conn.id),
                    "engine": engine,
                    "table": table,
                    "spice_name": ds["name"],
                    "from": ds["from"],
                }
            )

    spicepod = {
        "version": "v2",
        "kind": "Spicepod",
        "name": f"group_{int(group.id)}",
        # file_path forces env store to bind this dotenv (re-read on spicepod reload).
        "secrets": [
            {
                "from": "env",
                "name": "env",
                "params": {"file_path": "./.env"},
            }
        ],
        "datasets": datasets,
    }
    return spicepod, env_secrets, catalog


def spicepod_to_yaml(spicepod: Dict[str, Any]) -> str:
    return yaml.safe_dump(spicepod, sort_keys=False, default_flow_style=False)


def write_spicepod_bundle(
    directory: str | Path,
    spicepod: Dict[str, Any],
    env_secrets: Dict[str, str],
    *,
    merge_dotenv: bool = True,
) -> Path:
    """
    Write .env first, then spicepod.yaml.

    Order matters: pods-watcher reloads on yaml change; dotenv must already
    contain SPICE_CONN_* keys so the env secret store can resolve them.
    """
    out_dir = Path(directory)
    out_dir.mkdir(parents=True, exist_ok=True)
    spicepod_path = out_dir / "spicepod.yaml"
    dotenv_path = out_dir / ".env"

    # Ensure merged spicepod always points at local dotenv for secret reloads.
    secrets = list(spicepod.get("secrets") or [])
    if not secrets:
        secrets = [
            {
                "from": "env",
                "name": "env",
                "params": {"file_path": "./.env"},
            }
        ]
        spicepod = {**spicepod, "secrets": secrets}

    new_secret_keys: List[str] = []
    if merge_dotenv and env_secrets:
        existing: Dict[str, str] = {}
        if dotenv_path.exists():
            for line in dotenv_path.read_text(encoding="utf-8").splitlines():
                if not line.strip() or line.strip().startswith("#") or "=" not in line:
                    continue
                k, _, v = line.partition("=")
                existing[k.strip()] = v
        for key, value in env_secrets.items():
            if key not in existing or existing.get(key) != value:
                new_secret_keys.append(key)
            existing[key] = value
        dotenv_path.write_text(
            "\n".join(f"{k}={v}" for k, v in existing.items()) + "\n",
            encoding="utf-8",
        )
        # Bump mtime so any file watchers notice secrets before yaml.
        dotenv_path.touch()

    spicepod_path.write_text(spicepod_to_yaml(spicepod), encoding="utf-8")

    if new_secret_keys:
        # Marker for the compose Spice wrapper (restarts on new secrets).
        (out_dir / ".spice_secrets_changed").write_text(
            "\n".join(new_secret_keys) + "\n",
            encoding="utf-8",
        )
        _log.info(
            "[spicepod] new/updated secrets=%d (restart spiced if datasets fail auth)",
            len(new_secret_keys),
        )

    _log.info(
        "[spicepod] wrote %s datasets=%d",
        spicepod_path,
        len(spicepod.get("datasets") or []),
    )
    return spicepod_path


def annotate_schema_card_with_spice_names(
    schema_card: Dict[str, Any],
    catalog: Iterable[Dict[str, Any]],
) -> Dict[str, Any]:
    """Attach spice_name onto each schema-card table for SQL generation."""
    by_key = {
        (int(row["connection_id"]), str(row["table"])): str(row["spice_name"])
        for row in catalog
    }
    out = dict(schema_card)
    members_out: List[Dict[str, Any]] = []
    for member in schema_card.get("members") or []:
        m = dict(member)
        cid = int(m.get("connection_id") or 0)
        tables = m.get("tables") or {}
        spice_tables: Dict[str, str] = {}
        if isinstance(tables, dict):
            for table in tables.keys():
                spice_name = by_key.get((cid, str(table)))
                if spice_name:
                    spice_tables[str(table)] = spice_name
        m["spice_tables"] = spice_tables
        members_out.append(m)
    out["members"] = members_out
    out["spice_catalog"] = list(catalog)
    return out


def _spice_catalog_entries(schema_card: Optional[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Flatten spice_catalog + member spice_tables into catalog-like rows."""
    if not schema_card:
        return []
    rows: List[Dict[str, Any]] = []
    seen: set[str] = set()
    for row in schema_card.get("spice_catalog") or []:
        if not isinstance(row, dict):
            continue
        spice = str(row.get("spice_name") or "").strip()
        if not spice or spice.lower() in seen:
            continue
        seen.add(spice.lower())
        rows.append(
            {
                "connection_id": int(row.get("connection_id") or 0),
                "table": str(row.get("table") or "").strip(),
                "spice_name": spice,
                "engine": str(row.get("engine") or "").strip().lower(),
            }
        )
    for member in schema_card.get("members") or []:
        if not isinstance(member, dict):
            continue
        cid = int(member.get("connection_id") or 0)
        engine = str(member.get("engine") or "").strip().lower()
        for logical, spice in (member.get("spice_tables") or {}).items():
            spice_name = str(spice or "").strip()
            if not spice_name or spice_name.lower() in seen:
                continue
            seen.add(spice_name.lower())
            rows.append(
                {
                    "connection_id": cid,
                    "table": str(logical or "").strip(),
                    "spice_name": spice_name,
                    "engine": engine,
                }
            )
    return rows


def _spice_logical_to_dataset_map(
    schema_card: Optional[Dict[str, Any]],
    *,
    preferred_connection_id: int | None = None,
    table_bindings: Optional[Sequence[Dict[str, Any]]] = None,
) -> Dict[str, str]:
    """logical table name (lower) -> spice dataset name.

    Same logical name can exist on multiple engines (e.g. MySQL ``customers`` and
    Mongo ``customers`` → ``c357_customers`` / ``c359_customers``). Prefer
    grounded bindings, then preferred connection, then first catalog entry —
    never last-wins overwrite (that double-joins the mongo dataset).
    """
    from collections import defaultdict

    candidates: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
    for row in _spice_catalog_entries(schema_card):
        logical = str(row.get("table") or "").strip().lower()
        spice = str(row.get("spice_name") or "").strip()
        if not logical or not spice:
            continue
        candidates[logical].append(row)

    binding_conn: Dict[str, int] = {}
    for raw in table_bindings or []:
        if not isinstance(raw, dict):
            continue
        table = str(raw.get("table") or "").strip().lower()
        try:
            cid = int(raw.get("connection_id") or 0)
        except (TypeError, ValueError):
            cid = 0
        if table and cid:
            binding_conn[table] = cid

    pref_cid: int | None = None
    if preferred_connection_id is not None:
        try:
            pref_cid = int(preferred_connection_id)
        except (TypeError, ValueError):
            pref_cid = None

    mapping: Dict[str, str] = {}
    for logical, opts in candidates.items():
        if len(opts) == 1:
            mapping[logical] = opts[0]["spice_name"]
            continue
        want = binding_conn.get(logical) or pref_cid
        chosen = None
        if want:
            for opt in opts:
                if int(opt.get("connection_id") or 0) == want:
                    chosen = opt["spice_name"]
                    break
        if not chosen:
            # Prefer mysql/postgres over mongodb when still ambiguous.
            for engine in ("mysql", "postgresql", "postgres"):
                for opt in opts:
                    if opt.get("engine") == engine:
                        chosen = opt["spice_name"]
                        break
                if chosen:
                    break
        if not chosen:
            chosen = opts[0]["spice_name"]
        mapping[logical] = chosen
    return mapping


def normalize_sql_for_spice(sql: str) -> str:
    """Spice/DataFusion rejects MySQL backtick identifiers — strip them."""
    if not sql:
        return sql
    # `col` / `table.col` → col / table.col
    return re.sub(r"`([^`]+)`", r"\1", sql)


def _flatten_and_predicates(node: Any) -> List[Any]:
    """Flatten AND-tree into predicate list (sqlglot expressions)."""
    try:
        from sqlglot import exp
    except Exception:
        return [node] if node is not None else []
    if node is None:
        return []
    if isinstance(node, exp.And):
        return _flatten_and_predicates(node.this) + _flatten_and_predicates(
            node.expression
        )
    return [node]


def _build_and_predicates(parts: Sequence[Any]) -> Any:
    try:
        from sqlglot import exp
    except Exception:
        return None
    cleaned = [p for p in parts if p is not None]
    if not cleaned:
        return None
    out = cleaned[0]
    for part in cleaned[1:]:
        out = exp.And(this=out, expression=part)
    return out


def _column_table_and_name(node: Any) -> Optional[Tuple[str, str]]:
    try:
        from sqlglot import exp
    except Exception:
        return None
    if not isinstance(node, exp.Column):
        return None
    table = str(node.table or "").strip().lower()
    name = str(node.name or "").strip().lower()
    if not name:
        return None
    return table, name


def rewrite_correlated_exists_to_in(sql: str) -> str:
    """Rewrite correlated EXISTS into IN-subquery form for Spice/DataFusion.

    DataFusion federation often fails correlated EXISTS with errors like:
    ``No field named c.customer_id. Valid fields are __correlated_sq_1.customer_id``.

    Transforms::

        EXISTS (
          SELECT 1 FROM shipments sh
          WHERE sh.customer_id = c.customer_id AND sh.status = 'in_transit'
        )

    into::

        c.customer_id IN (
          SELECT DISTINCT sh.customer_id FROM shipments sh
          WHERE sh.status = 'in_transit'
        )
    """
    if not sql or "exists" not in sql.lower():
        return sql
    try:
        import sqlglot
        from sqlglot import exp
    except Exception:
        return sql

    tree = None
    for dialect in ("mysql", "postgres", ""):
        try:
            tree = sqlglot.parse_one(sql, read=dialect or None)
            if tree is not None:
                break
        except Exception:
            continue
    if tree is None:
        return sql

    changed = False
    for exists in list(tree.find_all(exp.Exists)):
        select = exists.this
        if isinstance(select, exp.Subquery):
            select = select.this
        if not isinstance(select, exp.Select):
            continue

        inner_names: set[str] = set()
        for table in select.find_all(exp.Table):
            if table.name:
                inner_names.add(str(table.name).strip().lower())
            alias = table.alias_or_name
            if alias:
                inner_names.add(str(alias).strip().lower())

        where = select.args.get("where")
        if where is None or where.this is None:
            continue

        preds = _flatten_and_predicates(where.this)
        outer_col = None
        inner_col = None
        remaining: List[Any] = []
        for pred in preds:
            if isinstance(pred, exp.EQ):
                left_meta = _column_table_and_name(pred.this)
                right_meta = _column_table_and_name(pred.expression)
                if left_meta and right_meta:
                    l_table, _l_col = left_meta
                    r_table, _r_col = right_meta
                    l_inner = bool(l_table) and l_table in inner_names
                    r_inner = bool(r_table) and r_table in inner_names
                    if l_inner and not r_inner:
                        inner_col, outer_col = pred.this, pred.expression
                        continue
                    if r_inner and not l_inner:
                        inner_col, outer_col = pred.expression, pred.this
                        continue
            remaining.append(pred)

        if outer_col is None or inner_col is None:
            continue

        new_select = select.copy()
        new_select.set("expressions", [inner_col.copy()])
        new_select.set("distinct", exp.Distinct())
        and_rest = _build_and_predicates(remaining)
        if and_rest is not None:
            new_select.set("where", exp.Where(this=and_rest))
        else:
            new_select.set("where", None)

        # sqlglot: col IN (SELECT ...) requires query=Subquery(Select)
        in_expr = exp.In(
            this=outer_col.copy(),
            query=exp.Subquery(this=new_select),
        )
        exists.replace(in_expr)
        changed = True

    if not changed:
        return sql
    try:
        return tree.sql(dialect="mysql")
    except Exception:
        return sql


def rewrite_sql_for_spice(
    sql: str,
    schema_card: Optional[Dict[str, Any]],
    *,
    preferred_connection_id: int | None = None,
    table_bindings: Optional[Sequence[Dict[str, Any]]] = None,
) -> str:
    """Rewrite planner SQL table refs to Spice dataset names (c{id}_{table}).

    Planner / grounding still speak logical names (`chats`, `users`); Spice
    registers unique datasets per connection. Map before execute.

    Dual-home SQL may already contain ``c359_customers``; leave those alone and
    map bare ``customers`` via bindings / preferred connection (usually MySQL).

    Federated Spice→MySQL pushdown fails on long qualified names like
    ``c357_customers.customer_id`` in multi-engine joins (ambiguous
    ``customer_id``). Preserve the original table qualifier as an alias:
    ``c357_customers AS customers`` so ``customers.customer_id`` stays valid.

    Also rewrites correlated EXISTS → IN before table rename — DataFusion
    federation mishandles EXISTS correlation across engines.
    """
    sql = rewrite_correlated_exists_to_in(sql or "")
    mapping = _spice_logical_to_dataset_map(
        schema_card,
        preferred_connection_id=preferred_connection_id,
        table_bindings=table_bindings,
    )
    spice_idents = {
        str(row.get("spice_name") or "").strip().lower()
        for row in _spice_catalog_entries(schema_card)
        if row.get("spice_name")
    }
    out = _rewrite_sql_tables_with_aliases(sql or "", mapping, spice_idents)
    return normalize_sql_for_spice(out)


def _rewrite_sql_tables_with_aliases(
    sql: str,
    mapping: Dict[str, str],
    spice_idents: set[str],
) -> str:
    """Rename FROM/JOIN tables to spice datasets; keep column qualifiers via aliases."""
    if not sql.strip():
        return sql
    try:
        import sqlglot
        from sqlglot import exp
    except Exception:
        return _rewrite_sql_tables_regex(sql, mapping, spice_idents)

    # Prefer mysql dialect (source SQL); fall back to generic parse.
    tree = None
    for dialect in ("mysql", "postgres", ""):
        try:
            tree = sqlglot.parse_one(sql, read=dialect or None)
            if tree is not None:
                break
        except Exception:
            continue
    if tree is None:
        return _rewrite_sql_tables_regex(sql, mapping, spice_idents)

    def resolve_spice(name: str) -> str | None:
        bare = (name or "").strip()
        if not bare:
            return None
        key = bare.lower()
        if key in mapping:
            return mapping[key]
        if key in spice_idents:
            return bare  # already a spice dataset
        return None

    for table in list(tree.find_all(exp.Table)):
        bare = str(table.name or "").strip()
        spice = resolve_spice(bare)
        if not spice or spice.lower() == bare.lower():
            # Already spice-named, or unknown — if already spice and no alias, ok.
            continue
        # Rename physical table to spice dataset.
        table.set("this", exp.to_identifier(spice, quoted=False))
        if table.alias:
            # FROM customers c → FROM c357_customers c
            continue
        # FROM customers → FROM c357_customers AS customers (keep qualifiers)
        table.set(
            "alias",
            exp.TableAlias(this=exp.to_identifier(bare, quoted=False)),
        )

    try:
        return tree.sql(dialect="mysql")
    except Exception:
        return _rewrite_sql_tables_regex(sql, mapping, spice_idents)


def _rewrite_sql_tables_regex(
    sql: str,
    mapping: Dict[str, str],
    spice_idents: set[str],
) -> str:
    """Fallback string rewrite when sqlglot is unavailable / cannot parse."""
    out = sql
    if not mapping:
        return out
    for logical, spice in sorted(mapping.items(), key=lambda kv: -len(kv[0])):
        if logical in spice_idents:
            continue
        esc = re.escape(logical)
        # FROM/JOIN customers AS x / customers x / customers
        # Prefer injecting AS logical when no alias present.
        def _from_join_repl(match: re.Match[str], *, _spice: str = spice, _logical: str = logical) -> str:
            prefix = match.group(1)
            alias = match.group(2)
            if alias:
                return f"{prefix}{_spice}{alias}"
            return f"{prefix}{_spice} AS {_logical}"

        out = re.sub(
            rf"(?i)(\b(?:FROM|JOIN)\s+){esc}(\s+(?:AS\s+)?[A-Za-z_][\w]*)?",
            _from_join_repl,
            out,
        )
        # Remaining bare logical refs (unlikely after FROM rewrite) → spice name
        patterns = [
            rf"(?i)\bspice\.public\.`?{esc}`?\b",
            rf"(?i)\bpublic\.`?{esc}`?\b",
            rf"(?i)`{esc}`",
        ]
        for pat in patterns:
            out = re.sub(pat, spice, out)
    return out


def group_allowed_spice_names(schema_card: Optional[Dict[str, Any]]) -> set[str]:
    """Spice dataset names this group may query (same pod ≠ shared allowlist)."""
    return {
        str(row.get("spice_name") or "").strip().lower()
        for row in _spice_catalog_entries(schema_card)
        if row.get("spice_name")
    }


def _normalize_relation_name(name: str) -> str:
    """Strip catalog/schema qualifiers → bare dataset / table ident."""
    raw = (name or "").strip().strip("`").strip('"')
    if not raw:
        return ""
    parts = [p for p in raw.replace("`", "").split(".") if p]
    return parts[-1].lower() if parts else ""


def extract_sql_relation_names(sql: str) -> set[str]:
    """Bare table/dataset names referenced by SQL (excludes CTE aliases)."""
    if not (sql or "").strip():
        return set()
    try:
        import sqlglot
        from sqlglot import exp

        names: set[str] = set()
        for tree in sqlglot.parse(sql, read="postgres") or []:
            if tree is None:
                continue
            cte_aliases = {
                str(c.alias_or_name or "").lower()
                for c in tree.find_all(exp.CTE)
                if c.alias_or_name
            }
            for table in tree.find_all(exp.Table):
                bare = _normalize_relation_name(table.name or "")
                if not bare or bare in cte_aliases:
                    continue
                names.add(bare)
        if names:
            return names
    except Exception as exc:
        _log.warning("[spicepod] sqlglot table extract failed; regex fallback: %s", exc)

    # Fallback: FROM/JOIN idents (same idea as grounding_node).
    cte_names = {
        m.lower()
        for m in re.findall(r"\bWITH\s+`?(\w+)`?\s+AS\s*\(", sql, flags=re.IGNORECASE)
    }
    found = re.findall(r"(?:FROM|JOIN)\s+`?([A-Za-z0-9_.]+)`?", sql, flags=re.IGNORECASE)
    return {
        n
        for raw in found
        for n in [_normalize_relation_name(raw)]
        if n and n not in cte_names
    }


class SpiceGroupIsolationError(ValueError):
    """SQL references datasets outside the active connection group."""


def assert_spice_sql_in_group(sql: str, schema_card: Optional[Dict[str, Any]]) -> None:
    """Reject SQL that touches datasets not in this group's catalog.

    Shared spicepod registers every group's datasets; isolation is enforced here
    so one group chat cannot JOIN/query another group's tables.
    """
    allowed = group_allowed_spice_names(schema_card)
    if not allowed:
        raise SpiceGroupIsolationError(
            "No Spice datasets are registered for this connection group."
        )
    referenced = extract_sql_relation_names(sql)
    # Ignore information_schema / spice runtime internals if ever present.
    ignored = {"information_schema", "task_history", "tables", "views", "columns", "schemata"}
    referenced = {n for n in referenced if n not in ignored}
    extras = sorted(referenced - allowed)
    if extras:
        raise SpiceGroupIsolationError(
            "Query references tables outside this connection group: "
            + ", ".join(extras)
        )
