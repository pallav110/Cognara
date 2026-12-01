"""Stage 2 — schema relatedness via MetaKB or TableInfo (no value sampling)."""

from __future__ import annotations

import asyncio
import json
import logging
import re
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Sequence, Set, Tuple

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from models import Connection, MetaKBDatabase, MetaKBField, MetaKBTable, TableInfo

logger = logging.getLogger(__name__)

_TOKEN_RE = re.compile(r"[a-z0-9]+")
_ID_HINTS = frozenset({"id", "uuid", "guid", "pk", "key", "objectid", "oid"})
_LOW_CARD_BAN = frozenset(
    {
        "status",
        "type",
        "state",
        "active",
        "enabled",
        "deleted",
        "flag",
        "country",
        "currency",
        "locale",
        "read",
        "unread",
    }
)

T_HIGH = 55.0
T_LOW = 35.0

# Normalized type compatibility buckets
_TYPE_BUCKETS = {
    "int": frozenset({"int", "integer", "bigint", "smallint", "tinyint", "mediumint", "number", "long", "serial"}),
    "uuid": frozenset({"uuid", "guid"}),
    "objectid": frozenset({"objectid", "oid", "bson"}),
    "string": frozenset({"str", "string", "varchar", "text", "char", "nvarchar", "longtext"}),
    "float": frozenset({"float", "double", "decimal", "numeric", "real"}),
}


@dataclass
class SchemaField:
    connection_id: int
    table: str
    field: str
    base_type: str
    is_pk: bool = False
    source: str = "unknown"  # metakb|table_info


@dataclass
class CandidateEdge:
    from_connection_id: int
    from_table: str
    from_field: str
    to_connection_id: int
    to_table: str
    to_field: str
    direction: str
    confidence: float
    name_similarity: float
    type_compatible: bool
    evidence: Dict[str, Any] = field(default_factory=dict)


@dataclass
class RelatednessResult:
    tier: str  # pass|ambiguous|reject
    score: float
    candidates: List[CandidateEdge] = field(default_factory=list)
    vetoes: List[str] = field(default_factory=list)
    message: Optional[str] = None
    signals: Dict[str, Any] = field(default_factory=dict)


def _stem(tok: str) -> str:
    t = (tok or "").lower()
    if len(t) > 3 and t.endswith("ies"):
        return t[:-3] + "y"
    if len(t) > 3 and t.endswith("ses"):
        return t[:-2]
    if len(t) > 3 and t.endswith("s") and not t.endswith("ss"):
        return t[:-1]
    return t


def _tokens(text: str) -> Set[str]:
    raw = {t for t in _TOKEN_RE.findall((text or "").lower()) if t}
    return raw | {_stem(t) for t in raw}


def _name_similarity(a: SchemaField, b: SchemaField) -> float:
    """Entity-qualified name similarity in 0..100."""
    a_entity = _tokens(a.table)
    b_entity = _tokens(b.table)
    a_field = _tokens(a.field)
    b_field = _tokens(b.field)

    def strip_id(toks: Set[str]) -> Set[str]:
        return {t for t in toks if t not in {"id", "ids", "uuid", "guid", "pk"}}

    a_core = strip_id(a_field) | (a_entity if a.field.lower() in {"id", "_id"} else set())
    b_core = strip_id(b_field) | (b_entity if b.field.lower() in {"id", "_id"} else set())

    # Classic FK: users.id ↔ messages.user_id
    if a.field.lower() in {"id", "_id"} and (b_core & a_entity):
        return 90.0
    if b.field.lower() in {"id", "_id"} and (a_core & b_entity):
        return 90.0

    if not a_core and not b_core:
        if a.field.lower() in {"id", "_id"} and b.field.lower() in {"id", "_id"}:
            return 15.0
        return 0.0

    inter = len(a_core & b_core)
    union = len(a_core | b_core) or 1
    base = 100.0 * inter / union

    if a_core & b_entity or b_core & a_entity:
        base = max(base, 70.0)

    return round(base, 2)


def _type_bucket(raw: str) -> Optional[str]:
    t = re.sub(r"[^a-z]", "", (raw or "").lower())
    for bucket, members in _TYPE_BUCKETS.items():
        if t in members or any(m in t for m in members):
            return bucket
    if "objectid" in t or t.endswith("oid"):
        return "objectid"
    return None


def _types_compatible(a: str, b: str) -> bool:
    ba, bb = _type_bucket(a), _type_bucket(b)
    if not ba or not bb:
        return True
    if ba == bb:
        return True
    if {ba, bb} <= {"uuid", "objectid", "string"}:
        return True
    if {ba, bb} == {"int", "string"}:
        return True
    return False


def _is_join_like(field: SchemaField) -> bool:
    name = (field.field or "").lower()
    tokens = _tokens(name)
    if tokens & _LOW_CARD_BAN and "id" not in name:
        return False
    if field.is_pk:
        return True
    if name == "id" or name.endswith("_id") or name.endswith("id"):
        return True
    if tokens & _ID_HINTS:
        return True
    return False


def _score_pair(a: SchemaField, b: SchemaField) -> Optional[CandidateEdge]:
    if a.connection_id == b.connection_id:
        return None
    if not _is_join_like(a) or not _is_join_like(b):
        return None
    type_ok = _types_compatible(a.base_type, b.base_type)
    name_sim = _name_similarity(a, b)
    if name_sim < 40.0:
        return None
    if not type_ok and name_sim < 70.0:
        return None

    # Prefer FK-like direction: non-PK / *_id → PK / entity.id
    if b.is_pk or b.field.lower() in {"id", "_id"}:
        frm, to = a, b
        direction = "A_refers_to_B"
    elif a.is_pk or a.field.lower() in {"id", "_id"}:
        frm, to = b, a
        direction = "A_refers_to_B"
    else:
        frm, to = a, b
        direction = "same_key"

    confidence = 0.55 * name_sim + 0.25 * (100.0 if type_ok else 40.0) + 0.20 * (
        100.0 if (to.is_pk or to.field.lower() in {"id", "_id"}) else 50.0
    )
    confidence = round(min(100.0, confidence), 2)

    return CandidateEdge(
        from_connection_id=frm.connection_id,
        from_table=frm.table,
        from_field=frm.field,
        to_connection_id=to.connection_id,
        to_table=to.table,
        to_field=to.field,
        direction=direction,
        confidence=confidence,
        name_similarity=name_sim,
        type_compatible=type_ok,
        evidence={
            "from_source": frm.source,
            "to_source": to.source,
            "from_type": frm.base_type,
            "to_type": to.base_type,
        },
    )


async def _load_metakb_fields(db: AsyncSession, connection_id: int) -> List[SchemaField]:
    catalog = (
        await db.execute(
            select(MetaKBDatabase).where(
                MetaKBDatabase.connection_id == connection_id,
                MetaKBDatabase.is_active == 1,
            )
        )
    ).scalar_one_or_none()
    if catalog is None:
        return []

    tables = (
        await db.execute(
            select(MetaKBTable).where(
                MetaKBTable.database_id == catalog.id,
                MetaKBTable.active == 1,
            )
        )
    ).scalars().all()
    if not tables:
        return []

    table_map = {t.id: t for t in tables}
    fields = (
        await db.execute(
            select(MetaKBField).where(
                MetaKBField.table_id.in_(list(table_map.keys())),
                MetaKBField.active == 1,
            )
        )
    ).scalars().all()

    out: List[SchemaField] = []
    for f in fields:
        table = table_map.get(f.table_id)
        if not table:
            continue
        out.append(
            SchemaField(
                connection_id=connection_id,
                table=str(table.name or ""),
                field=str(f.name or ""),
                base_type=str(f.base_type or f.effective_type or f.database_type or "unknown"),
                is_pk=bool(int(getattr(f, "database_is_pk", 0) or 0)),
                source="metakb",
            )
        )
    return out


def _parse_table_info_schema(schema_info: str) -> List[Tuple[str, str, bool]]:
    """Return list of (column_name, type, is_pk) from TableInfo.schema_info text/json."""
    raw = (schema_info or "").strip()
    if not raw:
        return []
    try:
        data = json.loads(raw)
    except json.JSONDecodeError:
        # Fallback: crude "col type" lines
        cols: List[Tuple[str, str, bool]] = []
        for line in raw.splitlines():
            parts = line.strip().split()
            if len(parts) >= 2:
                cols.append((parts[0], parts[1], "primary" in line.lower() or parts[0].lower() == "id"))
        return cols

    cols = []
    if isinstance(data, dict):
        # shapes: {columns: [...]} or {fields: [...]}
        items = data.get("columns") or data.get("fields") or data.get("schema") or []
        if isinstance(items, dict):
            for name, meta in items.items():
                if isinstance(meta, dict):
                    cols.append(
                        (
                            str(name),
                            str(meta.get("type") or meta.get("data_type") or "unknown"),
                            bool(meta.get("primary_key") or meta.get("is_pk") or str(name).lower() == "id"),
                        )
                    )
                else:
                    cols.append((str(name), str(meta), str(name).lower() == "id"))
            return cols
        if isinstance(items, list):
            data = items
    if isinstance(data, list):
        for item in data:
            if isinstance(item, dict):
                name = item.get("name") or item.get("column_name") or item.get("field")
                if not name:
                    continue
                typ = item.get("type") or item.get("data_type") or item.get("base_type") or "unknown"
                is_pk = bool(
                    item.get("primary_key")
                    or item.get("is_pk")
                    or item.get("pk")
                    or str(name).lower() == "id"
                )
                cols.append((str(name), str(typ), is_pk))
            elif isinstance(item, str):
                cols.append((item, "unknown", item.lower() == "id"))
    return cols


async def _load_table_info_fields(db: AsyncSession, connection_id: int) -> List[SchemaField]:
    rows = (
        await db.execute(select(TableInfo).where(TableInfo.connection_id == connection_id))
    ).scalars().all()
    out: List[SchemaField] = []
    for row in rows:
        for col_name, col_type, is_pk in _parse_table_info_schema(row.schema_info or ""):
            out.append(
                SchemaField(
                    connection_id=connection_id,
                    table=str(row.table_name or ""),
                    field=col_name,
                    base_type=col_type,
                    is_pk=is_pk,
                    source="table_info",
                )
            )
    return out


_SAFE_IDENT = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")


def _bson_type_name(value: Any) -> str:
    try:
        from bson import ObjectId

        if isinstance(value, ObjectId):
            return "objectid"
    except Exception:
        pass
    if value is None:
        return "null"
    if isinstance(value, bool):
        return "boolean"
    if isinstance(value, int) and not isinstance(value, bool):
        return "int"
    if isinstance(value, float):
        return "float"
    if isinstance(value, str):
        return "string"
    if isinstance(value, list):
        return "array"
    if isinstance(value, dict):
        return "document"
    return type(value).__name__.lower()


def _flatten_mongo_doc(
    doc: Dict[str, Any],
    *,
    prefix: str = "",
    depth: int = 0,
    max_depth: int = 2,
) -> Dict[str, str]:
    out: Dict[str, str] = {}
    if not isinstance(doc, dict) or depth > max_depth:
        return out
    for key, value in doc.items():
        path = f"{prefix}.{key}" if prefix else str(key)
        if isinstance(value, dict) and depth < max_depth:
            out.update(_flatten_mongo_doc(value, prefix=path, depth=depth + 1, max_depth=max_depth))
        else:
            out[path] = _bson_type_name(value)
    return out


def _load_live_mongodb_fields_sync(connection: Connection) -> List[SchemaField]:
    from pymongo import MongoClient
    from urllib.parse import quote_plus
    from utils.encryption import decrypt_password

    host = str(connection.host or "localhost").strip()
    port = int(connection.port or 27017)
    database = str(connection.database or "").strip()
    user = str(connection.username or "").strip()
    password = decrypt_password(connection.encrypted_password)
    if user:
        uri = (
            f"mongodb://{quote_plus(user)}:{quote_plus(password)}"
            f"@{host}:{port}/{database}?authSource=admin"
        )
    else:
        uri = f"mongodb://{host}:{port}/{database}"

    client = MongoClient(uri, serverSelectionTimeoutMS=5000)
    try:
        client.admin.command("ping")
        db = client[database]
        from metakb.drivers.mongo.sampling import list_authorized_collection_names

        collections = [
            name
            for name in list_authorized_collection_names(db)
            if not str(name).startswith("system.")
        ][:40]
        fields: List[SchemaField] = []
        for coll_name in collections:
            type_votes: Dict[str, str] = {}
            for doc in db[coll_name].find().limit(25):
                if not isinstance(doc, dict):
                    continue
                for path, typ in _flatten_mongo_doc(doc).items():
                    # Prefer first non-null type
                    if path not in type_votes or type_votes[path] in {"null", "document"}:
                        type_votes[path] = typ
            for path, typ in type_votes.items():
                leaf = path.split(".")[-1].lower()
                is_pk = path == "_id" or leaf == "id"
                fields.append(
                    SchemaField(
                        connection_id=int(connection.id),
                        table=str(coll_name),
                        field=path,
                        base_type=typ,
                        is_pk=is_pk,
                        source="live_mongo",
                    )
                )
        return fields
    finally:
        client.close()


def _load_live_mysql_fields_sync(connection: Connection) -> List[SchemaField]:
    from sqlalchemy import create_engine, text
    from urllib.parse import quote_plus
    from utils.encryption import decrypt_password

    host = str(connection.host or "localhost").strip()
    port = int(connection.port or 3306)
    database = str(connection.database or "").strip()
    user = str(connection.username or "").strip()
    password = quote_plus(decrypt_password(connection.encrypted_password))
    url = f"mysql+pymysql://{user}:{password}@{host}:{port}/{database}"
    engine = create_engine(url, pool_pre_ping=True, connect_args={"connect_timeout": 8})
    fields: List[SchemaField] = []
    try:
        with engine.connect() as conn:
            tables = conn.execute(text("SHOW TABLES")).fetchall()
            for row in tables[:80]:
                table = str(row[0] or "")
                if not table or not _SAFE_IDENT.match(table):
                    continue
                cols = conn.execute(text(f"SHOW COLUMNS FROM `{table}`")).fetchall()
                for col in cols:
                    # Field, Type, Null, Key, Default, Extra
                    name = str(col[0] or "")
                    typ = str(col[1] or "unknown")
                    key = str(col[3] or "").upper()
                    if not name:
                        continue
                    fields.append(
                        SchemaField(
                            connection_id=int(connection.id),
                            table=table,
                            field=name,
                            base_type=typ,
                            is_pk=key == "PRI" or name.lower() == "id",
                            source="live_mysql",
                        )
                    )
    finally:
        engine.dispose()
    return fields


async def _load_live_fields(connection: Connection) -> List[SchemaField]:
    import asyncio

    engine = str(getattr(connection, "type", "") or "").lower()
    try:
        if engine in {"mongodb", "mongo"}:
            return await asyncio.to_thread(_load_live_mongodb_fields_sync, connection)
        if engine == "mysql":
            return await asyncio.to_thread(_load_live_mysql_fields_sync, connection)
    except Exception as exc:
        logger.warning(
            "[relatedness] live schema probe failed connection_id=%s type=%s: %s",
            getattr(connection, "id", None),
            engine,
            exc,
        )
    return []


async def load_schema_fields(db: AsyncSession, connection: Connection) -> List[SchemaField]:
    fields = await _load_metakb_fields(db, int(connection.id))
    if fields:
        return fields
    fields = await _load_table_info_fields(db, int(connection.id))
    if fields:
        return fields
    # Fresh connections (esp. Mongo — no MetaKB) often have empty catalogs.
    # Probe live schema so group relatedness can still suggest join keys.
    return await _load_live_fields(connection)


def _corroboration_ok(candidates: Sequence[CandidateEdge]) -> bool:
    strong = [c for c in candidates if c.confidence >= T_HIGH and c.name_similarity >= 60.0]
    if len(strong) >= 2:
        return True
    if len(strong) == 1 and strong[0].name_similarity >= 70.0 and strong[0].type_compatible:
        return True
    return False


async def score_relatedness(
    db: AsyncSession,
    connections: Sequence[Connection],
) -> RelatednessResult:
    if len(connections) < 2:
        return RelatednessResult(
            tier="pass",
            score=100.0,
            message="Single member — relatedness skipped",
            signals={"reason": "single_member"},
        )

    fields_by_conn: Dict[int, List[SchemaField]] = {}
    # Concurrent, not sequential. Each member's schema may fall back to a
    # live database probe with a multi-second connect timeout, so probing N
    # members one after another made group creation wait N times that long.
    # The probes are independent, so they run together.
    probe_results = await asyncio.gather(
        *(load_schema_fields(db, conn) for conn in connections),
        return_exceptions=True,
    )
    for conn, result in zip(connections, probe_results):
        if isinstance(result, Exception):
            logger.warning(
                "[relatedness] schema probe failed connection_id=%s: %s",
                getattr(conn, "id", None),
                result,
            )
            fields_by_conn[int(conn.id)] = []
        else:
            fields_by_conn[int(conn.id)] = result

    empty = [cid for cid, fl in fields_by_conn.items() if not fl]
    if len(empty) == len(connections):
        return RelatednessResult(
            tier="reject",
            score=0.0,
            vetoes=["no_schema_metadata"],
            message=(
                "No schema metadata available yet for these connections. "
                "Live probe also found no tables/collections. "
                "Check credentials / that DBs have data, refresh schema, or manually map a join key."
            ),
            signals={"empty_connections": empty},
        )

    candidates: List[CandidateEdge] = []
    conn_ids = list(fields_by_conn.keys())
    for i, a_id in enumerate(conn_ids):
        for b_id in conn_ids[i + 1 :]:
            for a in fields_by_conn[a_id]:
                if not _is_join_like(a):
                    continue
                for b in fields_by_conn[b_id]:
                    if not _is_join_like(b):
                        continue
                    edge = _score_pair(a, b)
                    if edge is not None:
                        candidates.append(edge)

    # Dedupe by endpoints (keep highest confidence)
    best: Dict[Tuple, CandidateEdge] = {}
    for c in candidates:
        key = (
            c.from_connection_id,
            c.from_table.lower(),
            c.from_field.lower(),
            c.to_connection_id,
            c.to_table.lower(),
            c.to_field.lower(),
        )
        prev = best.get(key)
        if prev is None or c.confidence > prev.confidence:
            best[key] = c
    candidates = sorted(best.values(), key=lambda e: e.confidence, reverse=True)

    if not candidates:
        return RelatednessResult(
            tier="reject",
            score=0.0,
            vetoes=["no_candidate_pairs"],
            message=(
                "These sources don't appear related — no plausible join keys found. "
                "Create a separate group, or manually map a join key if you're sure."
            ),
            signals={
                "field_counts": {str(k): len(v) for k, v in fields_by_conn.items()},
            },
        )

    top = candidates[0].confidence
    score = round(top, 2)
    corroborated = _corroboration_ok(candidates)

    if score >= T_HIGH and corroborated:
        return RelatednessResult(
            tier="pass",
            score=score,
            candidates=candidates[:20],
            signals={"corroboration": True, "candidate_count": len(candidates)},
            message="Relatedness passed — join candidates found",
        )

    if score >= T_LOW:
        return RelatednessResult(
            tier="ambiguous",
            score=score,
            candidates=candidates[:20],
            signals={"corroboration": corroborated, "candidate_count": len(candidates)},
            message="Relatedness is ambiguous — confirm the suggested join keys",
        )

    return RelatednessResult(
        tier="reject",
        score=score,
        candidates=candidates[:10],
        vetoes=["score_below_threshold"],
        signals={"corroboration": corroborated, "candidate_count": len(candidates)},
        message=(
            "These sources don't appear related. "
            "Create a separate group, or manually map a join key if you're sure."
        ),
    )


def score_manual_pair(
    from_field: SchemaField,
    to_field: SchemaField,
) -> CandidateEdge:
    """Score a user-declared pair (always returns an edge; may be low confidence)."""
    name_sim = _name_similarity(from_field, to_field)
    type_ok = _types_compatible(from_field.base_type, to_field.base_type)
    confidence = 0.50 * name_sim + 0.30 * (100.0 if type_ok else 20.0) + 20.0  # manual intent boost
    confidence = round(min(100.0, confidence), 2)
    return CandidateEdge(
        from_connection_id=from_field.connection_id,
        from_table=from_field.table,
        from_field=from_field.field,
        to_connection_id=to_field.connection_id,
        to_table=to_field.table,
        to_field=to_field.field,
        direction="A_refers_to_B",
        confidence=confidence,
        name_similarity=name_sim,
        type_compatible=type_ok,
        evidence={"method": "manual", "warning": confidence < T_LOW},
    )
