import asyncio
import hashlib
import json
import logging
import re
import time
import uuid
from datetime import datetime, date, timedelta
from pathlib import Path
from types import SimpleNamespace

from bson import ObjectId
from fastapi import APIRouter, Depends, HTTPException, Query, BackgroundTasks, status, Request, UploadFile, File, Form
from fastapi.responses import Response, StreamingResponse
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import select, text, update, delete
from sqlalchemy.orm import selectinload
from typing import List, Dict, Any, Callable, Optional

from pydantic import ValidationError

logger = logging.getLogger(__name__)

# Regex to validate table/schema identifiers — only allows alphanumeric, underscores, and dots
_SAFE_IDENTIFIER_RE = re.compile(r'^[A-Za-z_][A-Za-z0-9_]*$')

from config.database import get_db
from config.settings import RefreshFrequency
from core.maven_db_guard import MavenDBAccessRestrictedError
from routers._graph_patch import patch_graph_for_join
from models import (
    User,
    Connection,
    ConnectionTablePreference,
    Dashboard,
    DashboardWidget,
    Chart,
    ConnectionGroup,
    ConnectionGroupMember,
)
from schemas import (
    ColumnUpdateRequest,
    ConnectionHealthResponse,
    ConnectionHealthTestResponse,
    ConnectionInfoCreate,
    ConnectionRefreshPauseRequest,
    ConnectionResponse,
    ConnectionSchemaRefreshDispatchResponse,
    ConnectionSchemaRefreshStatusResponse,
    ConnectionScheduleRequest,
    ConnectionTableContextResponse,
    ConnectionTableMetadataResponse,
    ConnectionTableRecommendationListResponse,
    ConnectionTableRecommendationResponse,
    ConnectionTableSelectionUpdateRequest,
    DocumentConnectionAnswerRequest,
    DocumentConnectionAnswerResponse,
    DocumentIngestStatusResponse,
    TableSelectionSaveRequest,
    TableSelectionSaveResponse,
    FileDetectedTableListResponse,
    FileParseStatusResponse,
    FileParseWarningListResponse,
    FileQueryRequest,
    FileQueryResponse,
    FileSheetSnapshotListResponse,
    TablePreferenceUpdateRequest,
    JoinCreateRequest,
    JoinUpdateRequest,
    JoinEntry,
    JoinDirections,
    JoinListResponse,
    JoinWarningResponse,
    UpdateConnectionPermissionsRequest,
)
from services.cache import redis_manager
from services.chart_refresh_connection_skip import (
    connection_health_payload,
    pause_connection_refresh,
    probe_connection_for_refresh,
    record_connection_refresh_failure,
    record_connection_refresh_success,
    resume_connection_refresh,
    sanitize_error_message,
)
from services.job_dispatcher import (
    dispatch_chart_refresh,
    dispatch_connection_schema_refresh,
)
from services.schema_refresh_jobs import get_schema_refresh_job
from utils.permissions import (
    calculate_connection_permission,
    get_accessible_connection_or_raise,
    CONNECTION_VISIBILITY_COMPANY_SHARED,
    CONNECTION_VISIBILITY_PERSONAL,
)
from core.dependencies import get_current_user
from core.connection_pool import build_connection_datasource_key, connection_pool
from utils.encryption import encrypt_password
from utils.db_helpers import (
    get_postgres_tables, get_mysql_tables, get_mongodb_collections, 
    get_mysql_table_data
)
from services.schema_cache import (
    warm_schema_cache,
    invalidate_table_names_cache,
    invalidate_table_schema_cache,
)
from services.connection_metadata_service import (
    ensure_connection_table_metadata,
    refresh_connection_table_metadata_from_source,
    replace_connection_table_metadata,
)
from services.file_ingestion.service import (
    spreadsheet_ingestion_orchestrator,
    spreadsheet_inspection_service,
    spreadsheet_refresh_coordinator,
)
from services.table_recommendation_service import (
    apply_connection_table_selection,
    get_connection_table_preferences,
    refresh_connection_table_preferences,
    refresh_connection_table_preferences_for_user,
    save_table_selection,
)
from services.s3_storage import (
    upload_company_document_to_s3_with_key,
    extract_s3_key_from_url,
    delete_company_document_from_s3,
)
from services.vector_db import upsert_join_point, delete_join_point
from services.tres_proxy import (
    get_tres_proxy_connection_payload,
    infer_proxy_port_from_url,
    is_remote_query_proxy_connection,
    is_tres_proxy_user,
    parse_mysql_schema_dump,
    resolve_user_tres_proxy_connection,
)


router = APIRouter()

FILE_SOURCE_CONNECTION_TYPES = {"excel", "gsheet"}
DOCUMENT_CONNECTION_TYPE = "document"
# Shared with the citation formatter and the anti-hallucination stripper so
# the three lists cannot drift apart again.
from document_intelligence.file_types import (
    DOCUMENT_UPLOAD_EXTENSIONS as _DOCUMENT_UPLOAD_EXTENSIONS_SHARED,
)

DOCUMENT_UPLOAD_EXTENSIONS = set(_DOCUMENT_UPLOAD_EXTENSIONS_SHARED)
_XLSX_MAX_BYTES = int(20 * 1024 * 1024)  # strict: reject >= 20MB
_CSV_MAX_BYTES = int(50 * 1024 * 1024)
_DOCUMENT_MAX_BYTES = int(100 * 1024 * 1024)


def _safe_content_filename(name: Any) -> str:
    """A filename token safe to interpolate into a Content-Disposition header.

    The connection name is user-supplied. Interpolated raw, a name with a
    quote or a newline could break out of the header and inject response
    headers. Anything outside a conservative set is replaced.
    """
    text = str(name or "").strip()
    text = re.sub(r"[^A-Za-z0-9._\- ]+", "_", text)
    text = re.sub(r"\s+", " ", text).strip()
    return text[:120] or "document"


@router.post("/file-sources/upload", tags=["File Sources"])
@router.post("/excel-sources", tags=["Excel Sources"])
@router.post("/document-sources/upload", tags=["Document Sources"])
async def upload_excel_source(
    request: Request,
    file: UploadFile = File(...),
    kind: str = Form("sheet_source"),
    current_user: User = Depends(get_current_user),
):
    """
    Upload a CSV/XLSX file (excel) or PDF/DOCX/XLSX (document) to object storage.
    Returns a public URL + key; frontend then creates a connection with that locator.
    """
    company_code = getattr(current_user, "company_id", None)
    if not company_code:
        raise HTTPException(status_code=400, detail="User company_id is required for uploads.")

    filename = file.filename or ""
    ext = Path(filename).suffix.lower()
    normalized_kind = (kind or "sheet_source").strip().lower()
    if "document-sources" in (request.url.path or "") and normalized_kind == "sheet_source":
        normalized_kind = "document"
    is_document_upload = normalized_kind in {"document", "doc_intel"}

    if is_document_upload:
        if ext not in DOCUMENT_UPLOAD_EXTENSIONS:
            # The message names the accepted formats rather than a
            # three-item list that no longer matches the allow-list.
            supported = ", ".join(sorted(DOCUMENT_UPLOAD_EXTENSIONS))
            raise HTTPException(
                status_code=400,
                detail=f"Unsupported document type {ext!r}. Supported: {supported}.",
            )
        data = await file.read()
        if len(data) > _DOCUMENT_MAX_BYTES:
            raise HTTPException(
                status_code=400,
                detail="Document too large. Max supported size is 100MB.",
            )
        try:
            file.file.seek(0)
        except Exception:
            raise HTTPException(status_code=400, detail="Could not rewind uploaded file for storage.")
        file_url, file_key = await upload_company_document_to_s3_with_key(
            company_code=company_code,
            kind="doc_intel",
            upload=file,
        )
        return {
            "fileUrl": file_url,
            "file_url": file_url,
            "fileKey": file_key,
            "fileName": filename,
            "extension": ext,
            "type": "document",
        }

    if ext not in {".csv", ".xlsx"}:
        raise HTTPException(status_code=400, detail="Only .csv and .xlsx files are allowed.")

    data = await file.read()
    size_bytes = len(data)

    if ext == ".xlsx":
        if size_bytes >= _XLSX_MAX_BYTES:
            raise HTTPException(
                status_code=400,
                detail="XLSX file too large. Max supported size is just under 20MB.",
            )
    else:
        if size_bytes > _CSV_MAX_BYTES:
            raise HTTPException(
                status_code=400,
                detail="CSV file too large. Max supported size is 50MB.",
            )

    # Rewind for the S3 upload helper (it reads from `file`).
    try:
        file.file.seek(0)
    except Exception:
        # If rewind fails, fall back to failure so we don't upload an empty file.
        raise HTTPException(status_code=400, detail="Could not rewind uploaded file for storage.")

    file_url, file_key = await upload_company_document_to_s3_with_key(
        company_code=company_code,
        kind=kind,
        upload=file,
    )

    return {
        "fileUrl": file_url,
        "fileKey": file_key,
        "fileName": filename,
        "extension": ext,
        "type": "excel",
    }


def _build_connection_table_context_response(
    *,
    connection_id: int,
    user_id: int,
    recommendation_status: str,
    search: Optional[str],
    page: Optional[int],
    page_size: Optional[int],
    total_table_count: int,
    has_more: bool,
    tables: List[Dict[str, Any]],
    debug: List[str] = None,
) -> ConnectionTableContextResponse:
    if debug is None:
        debug = []
    return ConnectionTableContextResponse(
        connection_id=connection_id,
        generated_for_user_id=user_id,
        recommendation_status=recommendation_status,
        search=search,
        page=page,
        page_size=page_size,
        total_table_count=total_table_count,
        has_more=has_more,
        tables=tables,
        debug=debug,
    )


def _connection_datasource_details(connection: Connection) -> Dict[str, Any]:
    raw_read_only = getattr(connection, "is_read_only", 1)
    if raw_read_only is None:
        raw_read_only = 1
    raw_timeout = getattr(connection, "statement_timeout_ms", 30000)
    if raw_timeout is None:
        raw_timeout = 30000

    return {
        "type": connection.type,
        "host": connection.host,
        "port": connection.port,
        "database": connection.database,
        "username": connection.username,
        "encrypted_password": connection.encrypted_password,
        "schema_name": getattr(connection, "schema_name", None),
        "ssl_mode": getattr(connection, "ssl_mode", "prefer") or "prefer",
        "is_read_only": bool(raw_read_only),
        "statement_timeout_ms": int(raw_timeout),
    }


async def _refresh_file_source_connection(
    *,
    db: AsyncSession,
    connection: Connection,
    current_user: User,
) -> None:
    """Validate a file source by parsing it, not by opening a SQL pool.

    Excel/CSV and Google Sheet connections are executed through the bounded
    DuckDB file-ingestion path.  They deliberately have no SQLAlchemy pool, so
    treating a missing pool as a failed connection leaves a newly created file
    source degraded and without the metadata required by the KB pipeline.
    """
    try:
        await refresh_connection_table_metadata_from_source(
            db,
            user=current_user,
            connection=connection,
        )
        await record_connection_refresh_success(
            db,
            connection.id,
            redis_client=redis_manager.redis_client,
        )
    except Exception as exc:
        await record_connection_refresh_failure(
            db,
            connection.id,
            sanitize_error_message(exc),
            redis_client=redis_manager.redis_client,
        )


def _normalize_connection_visibility(
    visibility: Optional[str],
    *,
    current_user: User,
) -> str:
    normalized = (visibility or CONNECTION_VISIBILITY_PERSONAL).strip().lower()
    if normalized not in (CONNECTION_VISIBILITY_PERSONAL, CONNECTION_VISIBILITY_COMPANY_SHARED):
        raise HTTPException(
            status_code=400,
            detail="visibility must be 'personal' or 'company_shared'",
        )
    if normalized == CONNECTION_VISIBILITY_COMPANY_SHARED and not current_user.is_admin():
        raise HTTPException(
            status_code=403,
            detail="Only admins can create or update company-shared connections",
        )
    return normalized


def _apply_connection_scope_fields(
    connection: Connection,
    *,
    current_user: User,
    visibility: Optional[str],
) -> None:
    company_code = getattr(current_user, "company_id", None)
    if company_code:
        connection.company_code = company_code
    connection.visibility = _normalize_connection_visibility(visibility, current_user=current_user)


async def _can_manage_connection_permissions(
    *,
    current_user: User,
    connection: Connection,
    db: AsyncSession,
) -> bool:
    if connection.user_id == current_user.id:
        return True
    if not current_user.is_admin():
        return False
    permission = await calculate_connection_permission(current_user, connection, db)
    return permission == "delete"


def _connection_list_response(
    connection: Connection,
    *,
    permission: Optional[str],
    current_user: User,
) -> ConnectionResponse:
    return ConnectionResponse.from_orm(
        connection,
        permission=permission,
        is_shared=connection.user_id != current_user.id,
    )


def _group_as_connection_response(group: ConnectionGroup) -> ConnectionResponse:
    """Synthetic connection row so chat picker uses GET /connections only."""
    members: List[Dict[str, Any]] = []
    for m in group.members or []:
        conn = getattr(m, "connection", None)
        members.append(
            {
                "connection_id": int(m.connection_id),
                "connection_name": getattr(conn, "connection_name", None) if conn else None,
                "role": m.role,
                "member_status": m.member_status,
                "engine": getattr(conn, "type", None) if conn else None,
            }
        )
    name = (group.name or "").strip() or f"Group #{group.id}"
    return ConnectionResponse(
        id=int(group.id),
        type="group",
        connectionName=name,
        host="",
        port="0",
        database="",
        username="",
        user_id=int(group.user_id),
        isConnected=1 if str(group.status or "") == "active" else 0,
        company_code=group.company_code,
        visibility="personal",
        role_permissions=[],
        permission="delete",
        is_shared=False,
        status=group.status,
        members=members,
    )


async def _list_active_groups_as_connections(
    *,
    db: AsyncSession,
    current_user: User,
) -> List[ConnectionResponse]:
    """Active connection groups exposed as type=group on the connections list."""
    stmt = (
        select(ConnectionGroup)
        .where(
            ConnectionGroup.user_id == current_user.id,
            ConnectionGroup.status == "active",
        )
        .options(
            selectinload(ConnectionGroup.members).selectinload(ConnectionGroupMember.connection),
        )
        .order_by(ConnectionGroup.updated_at.desc())
    )
    groups = (await db.execute(stmt)).scalars().all()
    return [_group_as_connection_response(g) for g in groups]


async def _list_accessible_connections(
    *,
    db: AsyncSession,
    current_user: User,
    owned_only: bool,
    company_code: Optional[str] = None,
) -> List[ConnectionResponse]:
    authenticated_company_code = getattr(current_user, "company_id", None)
    effective_company_code = (
        company_code if current_user.is_superadmin() else authenticated_company_code
    )

    if owned_only:
        stmt = select(Connection).where(
            Connection.user_id == current_user.id,
            Connection.is_deleted == 0,
        )
        if effective_company_code:
            stmt = stmt.where(Connection.company_code == effective_company_code)
        result = await db.execute(stmt)
        connections = list(result.scalars().all())
        from document_intelligence import ingest as doc_ingest

        await doc_ingest.attach_document_ingest_fields(db, connections)
        return [
            _connection_list_response(conn, permission="delete", current_user=current_user)
            for conn in connections
        ]

    if current_user.is_superadmin():
        stmt = select(Connection).where(Connection.is_deleted == 0)
        if effective_company_code:
            stmt = stmt.where(Connection.company_code == effective_company_code)
        result = await db.execute(stmt)
        connections = list(result.scalars().all())
        from document_intelligence import ingest as doc_ingest

        await doc_ingest.attach_document_ingest_fields(db, connections)
        return [
            _connection_list_response(conn, permission="delete", current_user=current_user)
            for conn in connections
        ]

    company_code = authenticated_company_code
    accessible: Dict[int, tuple[Connection, str]] = {}

    stmt_owned = select(Connection).where(
        Connection.user_id == current_user.id,
        Connection.is_deleted == 0,
    )
    if company_code:
        stmt_owned = stmt_owned.where(Connection.company_code == company_code)
    owned = (await db.execute(stmt_owned)).scalars().all()
    for conn in owned:
        accessible[conn.id] = (conn, "delete")

    if current_user.is_admin() and company_code:
        stmt_company = select(Connection).where(
            Connection.is_deleted == 0,
            Connection.company_code == company_code,
            Connection.user_id != current_user.id,
        )
        company_connections = (await db.execute(stmt_company)).scalars().all()
        for conn in company_connections:
            accessible[conn.id] = (conn, "delete")
    elif company_code:
        stmt_others = select(Connection).where(
            Connection.is_deleted == 0,
            Connection.company_code == company_code,
            Connection.user_id != current_user.id,
        )
        others = (await db.execute(stmt_others)).scalars().all()
        for conn in others:
            if conn.id in accessible:
                continue
            perm = await calculate_connection_permission(current_user, conn, db)
            if perm:
                accessible[conn.id] = (conn, perm)
    else:
        stmt_others = select(Connection).where(
            Connection.user_id != current_user.id,
            Connection.is_deleted == 0,
        )
        others = (await db.execute(stmt_others)).scalars().all()
        for conn in others:
            if conn.id in accessible:
                continue
            perm = await calculate_connection_permission(current_user, conn, db)
            if perm:
                accessible[conn.id] = (conn, perm)

    remaining = [conn for conn, _perm in accessible.values()]
    from document_intelligence import ingest as doc_ingest

    await doc_ingest.attach_document_ingest_fields(db, remaining)
    return [
        _connection_list_response(conn, permission=perm, current_user=current_user)
        for conn, perm in accessible.values()
    ]


async def _list_shared_connections(
    *,
    db: AsyncSession,
    current_user: User,
) -> List[ConnectionResponse]:
    company_code = getattr(current_user, "company_id", None)
    stmt = select(Connection).where(
        Connection.user_id != current_user.id,
        Connection.is_deleted == 0,
    )
    if company_code:
        stmt = stmt.where(Connection.company_code == company_code)
    result = await db.execute(stmt)
    connections = list(result.scalars().all())
    from document_intelligence import ingest as doc_ingest

    await doc_ingest.attach_document_ingest_fields(db, connections)

    shared: List[ConnectionResponse] = []
    for connection in connections:
        perm = await calculate_connection_permission(current_user, connection, db)
        if perm is not None:
            shared.append(
                _connection_list_response(connection, permission=perm, current_user=current_user)
            )
    return shared


def _resolve_connection_delete_scope_ids(
    *,
    current_user: User,
    target_connection: Connection,
    candidate_connections: List[Connection],
    owner_company_by_user_id: Dict[int, Optional[str]],
) -> List[int]:
    """DELETE affects only the connection id in the request path."""
    return [target_connection.id]


def _is_document_connection(connection: Connection) -> bool:
    return str(getattr(connection, "type", "") or "").lower() == DOCUMENT_CONNECTION_TYPE


def _raise_if_document_sql_unsupported(connection: Connection) -> None:
    if _is_document_connection(connection):
        raise HTTPException(
            status_code=400,
            detail={
                "supported": False,
                "message": "Document connections do not support SQL tables, schema refresh, or query preview. Use GET /connections/{id}/ingest-status and POST /connections/{id}/answer.",
            },
        )


async def _require_accessible_document_connection(
    db: AsyncSession,
    *,
    connection_id: int,
    current_user: User,
    require_write: bool = False,
) -> Connection:
    """Load a document connection the caller may use.

    `require_write=True` is for endpoints that change the connection --
    adding a document, replacing the file. Read permission is not enough for
    those: a user who can only *read* the document must not be able to
    upload a new file into it.
    """
    connection = await get_accessible_connection_or_raise(
        db,
        connection_id=connection_id,
        current_user=current_user,
    )
    if not _is_document_connection(connection):
        raise HTTPException(
            status_code=400,
            detail="This endpoint is only available for document connections.",
        )
    if require_write:
        from utils.permissions import calculate_connection_permission

        permission = await calculate_connection_permission(current_user, connection, db)
        if permission not in ("edit", "delete"):
            raise HTTPException(
                status_code=403,
                detail="You need edit access to this document connection to change it.",
            )
    return connection


def _normalize_optional_text(value: Any) -> Optional[str]:
    if value is None:
        return None
    text_value = str(value).strip()
    return text_value or None


def _require_file_source_connection(connection: Connection) -> Connection:
    connection_type = str(getattr(connection, "type", "") or "").lower()
    if connection_type not in FILE_SOURCE_CONNECTION_TYPES:
        raise HTTPException(
            status_code=400,
            detail="This endpoint is only available for Excel and Google Sheet connections.",
        )
    return connection


def _filter_by_table_name(items: List[Dict[str, Any]], search: Optional[str]) -> List[Dict[str, Any]]:
    normalized_search = _normalize_optional_text(search)
    if not normalized_search:
        return list(items)
    search_value = normalized_search.lower()
    return [
        item for item in items
        if search_value in str(item.get("table_name") or "").lower()
    ]


def _paginate_items(
    items: List[Dict[str, Any]],
    *,
    page: Optional[int],
    page_size: int,
) -> tuple[List[Dict[str, Any]], int, bool]:
    total_count = len(items)
    if page is None:
        return list(items), total_count, False

    start_index = max(page - 1, 0) * page_size
    end_index = start_index + page_size
    paged_items = list(items[start_index:end_index])
    has_more = end_index < total_count
    return paged_items, total_count, has_more


def _select_recommendations_for_tables(
    recommendations: List[Dict[str, Any]],
    table_names: List[str],
) -> List[Dict[str, Any]]:
    if not table_names:
        return []
    recommendation_map = {
        str(item.get("table_name")): item
        for item in recommendations
        if item.get("table_name")
    }
    return [
        recommendation_map[table_name]
        for table_name in table_names
        if table_name in recommendation_map
    ]


def _split_table_context_payload(
    *,
    tables: List[Dict[str, Any]],
    recommendations: List[Dict[str, Any]],
    page: Optional[int],
    page_size: int,
) -> tuple[List[Dict[str, Any]], List[Dict[str, Any]], int, int, bool]:
    recommended_rows = [
        item for item in recommendations
        if bool(item.get("is_recommended")) and item.get("table_name")
    ]
    recommended_table_names = {
        str(item.get("table_name")).strip().lower()
        for item in recommended_rows
        if str(item.get("table_name") or "").strip()
    }

    remaining_tables = [
        item for item in tables
        if str(item.get("table_name") or "").strip().lower() not in recommended_table_names
    ]

    paged_remaining_tables, _, has_more = _paginate_items(
        remaining_tables,
        page=page,
        page_size=page_size,
    )

    return (
        recommended_rows,
        paged_remaining_tables,
        len(tables),
        len(recommended_rows),
        has_more,
    )


async def _resolve_connection_for_request(
    *,
    db: AsyncSession,
    current_user: User,
    connection_id: Optional[int],
) -> Connection:
    connection: Optional[Connection] = None
    if connection_id is not None:
        stmt = select(Connection).where(
            Connection.id == connection_id,
            Connection.is_deleted == 0,
        )
        result = await db.execute(stmt)
        connection = result.scalar_one_or_none()
        if connection:
            permission = await calculate_connection_permission(current_user, connection, db)
            if not permission:
                raise HTTPException(status_code=403, detail="Access denied")
            return connection

    proxy_connection = await resolve_user_tres_proxy_connection(db, current_user)
    if proxy_connection is not None:
        print(
            f"[TRES_PROXY] auto-resolved proxy connection "
            f"user_id={current_user.id} requested_connection_id={connection_id} "
            f"resolved_connection_id={proxy_connection.id}"
        )
        return proxy_connection

    if connection_id is None:
        raise HTTPException(status_code=400, detail="connection_id is required for this user.")
    raise HTTPException(status_code=404, detail="Connection not found")


def _extract_schema_upload(form: Any) -> Optional[UploadFile]:
    for key in ("schema_file", "file", "files", "config_file", "config_files"):
        items = form.getlist(key)
        for item in items:
            if getattr(item, "filename", None) is not None and hasattr(item, "read"):
                return item
    return None


async def _read_uploaded_schema_text(upload: UploadFile) -> str:
    file_bytes = await upload.read()
    if not file_bytes:
        raise HTTPException(status_code=400, detail="Uploaded schema file is empty.")
    for encoding in ("utf-8", "utf-8-sig", "latin-1"):
        try:
            return file_bytes.decode(encoding)
        except UnicodeDecodeError:
            continue
    raise HTTPException(status_code=400, detail="Could not decode the uploaded schema file.")


async def _parse_connection_request(
    request: Request,
    *,
    current_user: User,
) -> tuple[ConnectionInfoCreate, Optional[UploadFile], bool]:
    content_type = (request.headers.get("content-type") or "").lower()
    schema_file: Optional[UploadFile] = None
    document_upload: Optional[UploadFile] = None

    if "multipart/form-data" in content_type or "application/x-www-form-urlencoded" in content_type:
        form = await request.form()
        raw_read_only = form.get("is_read_only")
        if raw_read_only is not None:
            parsed_read_only = str(raw_read_only).strip().lower() in ("true", "1", "yes", "on")
        else:
            parsed_read_only = True

        raw_timeout = form.get("statement_timeout_ms")
        try:
            parsed_timeout = int(raw_timeout) if raw_timeout is not None else 30000
        except (ValueError, TypeError):
            parsed_timeout = 30000

        payload = {
            "type": form.get("type"),
            "connectionName": form.get("connectionName"),
            "host": form.get("host"),
            "port": form.get("port"),
            "database": form.get("database"),
            "username": form.get("username"),
            "password": form.get("password"),
            "schemaName": form.get("schemaName"),
            "ssl_mode": form.get("ssl_mode") or "prefer",
            "is_read_only": parsed_read_only,
            "statement_timeout_ms": parsed_timeout,
            "role_permissions": json.loads(form.get("role_permissions") or "[]")
            if (form.get("role_permissions") or "").strip()
            else [],
            "visibility": form.get("visibility") or CONNECTION_VISIBILITY_PERSONAL,
        }
        schema_file = _extract_schema_upload(form)
        raw_doc = form.get("file")
        if raw_doc is not None and hasattr(raw_doc, "filename") and getattr(raw_doc, "filename", None):
            document_upload = raw_doc  # type: ignore[assignment]
    else:
        try:
            payload = await request.json()
        except Exception:
            payload = {}

    proxy_user = is_tres_proxy_user(current_user)
    if proxy_user:
        print(
            f"[TRES_PROXY] routing request through proxy mode "
            f"user_id={current_user.id} connection_name={payload.get('connectionName')!r} "
            f"content_type={content_type or 'unknown'} schema_file={bool(schema_file)}"
        )
        proxy_payload = get_tres_proxy_connection_payload(
            database_name=_normalize_optional_text(payload.get("database")),
            username=_normalize_optional_text(payload.get("username")) or current_user.username,
        )
        payload["type"] = proxy_payload["type"]
        payload["host"] = proxy_payload["host"]
        payload["port"] = proxy_payload["port"]
        payload["database"] = proxy_payload["database"]
        payload["username"] = proxy_payload["username"]
        payload["password"] = proxy_payload["password"]

    source_type = str(payload.get("type") or "").strip().lower()
    if source_type == "gsheet":
        sheet_url = (
            _normalize_optional_text(payload.get("url"))
            or _normalize_optional_text(payload.get("host"))
            or _normalize_optional_text(payload.get("database"))
        )
        if not sheet_url:
            raise HTTPException(status_code=400, detail="Google Sheet URL is required.")
        payload["host"] = sheet_url
        payload["database"] = payload.get("database") or sheet_url
        payload["port"] = payload.get("port") or "0"
        payload["username"] = payload.get("username") or "__duckdb__"
        payload["password"] = payload.get("password") or "__duckdb__"
    elif source_type == "excel":
        file_path = (
            _normalize_optional_text(payload.get("file_path"))
            or _normalize_optional_text(payload.get("host"))
            or _normalize_optional_text(payload.get("database"))
        )
        if not file_path:
            raise HTTPException(status_code=400, detail="Excel/CSV file path is required.")
        payload["host"] = file_path
        payload["database"] = payload.get("database") or file_path
        payload["port"] = payload.get("port") or "0"
        payload["username"] = payload.get("username") or "__duckdb__"
        payload["password"] = payload.get("password") or "__duckdb__"
    elif source_type == DOCUMENT_CONNECTION_TYPE:
        company_code = getattr(current_user, "company_id", None)
        if not company_code:
            raise HTTPException(status_code=400, detail="User company_id is required for document connections.")

        if document_upload is not None:
            ext = Path(document_upload.filename or "").suffix.lower()
            if ext not in DOCUMENT_UPLOAD_EXTENSIONS:
                supported = ", ".join(sorted(DOCUMENT_UPLOAD_EXTENSIONS))
                raise HTTPException(
                    status_code=400,
                    detail=f"Unsupported document type {ext!r}. Supported: {supported}.",
                )
            file_url, _file_key = await upload_company_document_to_s3_with_key(
                company_code=company_code,
                kind="doc_intel",
                upload=document_upload,
            )
            payload["host"] = file_url
            payload["database"] = file_url
            if not _normalize_optional_text(payload.get("connectionName")):
                payload["connectionName"] = document_upload.filename or "document.pdf"
        else:
            file_path = (
                _normalize_optional_text(payload.get("file_path"))
                or _normalize_optional_text(payload.get("fileUrl"))
                or _normalize_optional_text(payload.get("file_url"))
                or _normalize_optional_text(payload.get("host"))
                or _normalize_optional_text(payload.get("database"))
            )
            if not file_path:
                raise HTTPException(
                    status_code=400,
                    detail="Document file URL/key is required (host/database or multipart file).",
                )
            payload["host"] = file_path
            payload["database"] = payload.get("database") or file_path

        if document_upload is not None and not _normalize_optional_text(
            payload.get("document_filename")
        ):
            payload["document_filename"] = document_upload.filename

        payload["type"] = DOCUMENT_CONNECTION_TYPE
        payload["port"] = payload.get("port") or "0"
        payload["username"] = payload.get("username") or "__document__"
        payload["password"] = payload.get("password") or "__document__"

    try:
        parsed = ConnectionInfoCreate(**payload)
    except ValidationError as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=exc.errors(),
        ) from exc
    return parsed, schema_file, proxy_user


async def _create_proxy_connection(
    *,
    connection: ConnectionInfoCreate,
    schema_file: UploadFile,
    db: AsyncSession,
    current_user: User,
) -> Connection:
    schema_sql = await _read_uploaded_schema_text(schema_file)
    try:
        resolved_database, parsed_tables = parse_mysql_schema_dump(
            schema_sql,
            database_name=connection.database,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    print(
        f"[TRES_PROXY] parsed uploaded schema for create "
        f"user_id={current_user.id} connection_name={connection.connectionName!r} "
        f"database={resolved_database} tables={len(parsed_tables)} "
        f"file={schema_file.filename!r}"
    )

    new_connection = Connection(
        type="mysql",
        connection_name=connection.connectionName,
        host=connection.host,
        port=infer_proxy_port_from_url(connection.host),
        database=resolved_database,
        username=connection.username,
        encrypted_password=encrypt_password(connection.password),
        user_id=current_user.id,
        isConnected=0,
        health_status="unknown",
    )
    _apply_connection_scope_fields(
        new_connection,
        current_user=current_user,
        visibility=connection.visibility,
    )

    if connection.role_permissions:
        new_connection.set_role_permissions(connection.role_permissions)

    db.add(new_connection)
    await db.commit()
    await db.refresh(new_connection)

    try:
        await replace_connection_table_metadata(
            db,
            user_id=current_user.id,
            connection=new_connection,
            tables=parsed_tables,
            metadata_status=f"uploaded:{Path(schema_file.filename or 'schema.sql').name}",
        )
    except Exception:
        await db.delete(new_connection)
        await db.commit()
        raise

    probe_ok, _probe_error = await probe_connection_for_refresh(new_connection)
    if probe_ok:
        await record_connection_refresh_success(
            db,
            new_connection.id,
            redis_client=redis_manager.redis_client,
        )
    else:
        await record_connection_refresh_failure(
            db,
            new_connection.id,
            _probe_error or "could not connect to source (create proxy probe failed)",
            redis_client=redis_manager.redis_client,
        )
    await db.refresh(new_connection)

    print(
        f"[TRES_PROXY] created proxy-backed connection "
        f"connection_id={new_connection.id} user_id={current_user.id} "
        f"database={new_connection.database} probe_ok={probe_ok}"
    )

    return new_connection


async def _update_proxy_connection(
    *,
    db_connection: Connection,
    connection: ConnectionInfoCreate,
    schema_file: Optional[UploadFile],
    db: AsyncSession,
    current_user: User,
) -> None:
    db_connection.type = "mysql"
    db_connection.connection_name = connection.connectionName
    db_connection.host = connection.host
    db_connection.port = infer_proxy_port_from_url(connection.host)
    db_connection.database = connection.database
    db_connection.username = connection.username
    db_connection.encrypted_password = encrypt_password(connection.password)
    db_connection.isConnected = 0

    if connection.role_permissions is not None:
        db_connection.set_role_permissions(connection.role_permissions)

    db_connection.company_code = getattr(current_user, "company_id", None) or db_connection.company_code
    db_connection.visibility = _normalize_connection_visibility(
        connection.visibility,
        current_user=current_user,
    )

    await db.commit()
    await db.refresh(db_connection)

    probe_ok, _probe_error = await probe_connection_for_refresh(db_connection)
    if probe_ok:
        await record_connection_refresh_success(
            db,
            db_connection.id,
            redis_client=redis_manager.redis_client,
        )
    else:
        await record_connection_refresh_failure(
            db,
            db_connection.id,
            _probe_error or "could not connect to source (update proxy probe failed)",
            redis_client=redis_manager.redis_client,
        )
    await db.refresh(db_connection)

    if schema_file is not None:
        schema_sql = await _read_uploaded_schema_text(schema_file)
        try:
            resolved_database, parsed_tables = parse_mysql_schema_dump(
                schema_sql,
                database_name=connection.database or db_connection.database,
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

        print(
            f"[TRES_PROXY] refreshing uploaded schema "
            f"connection_id={db_connection.id} user_id={current_user.id} "
            f"database={resolved_database} tables={len(parsed_tables)} "
            f"file={schema_file.filename!r}"
        )

        db_connection.database = resolved_database
        await db.commit()
        await db.refresh(db_connection)
        await replace_connection_table_metadata(
            db,
            user_id=current_user.id,
            connection=db_connection,
            tables=parsed_tables,
            metadata_status=f"uploaded:{Path(schema_file.filename or 'schema.sql').name}",
        )

@router.post("/connections", response_model=ConnectionResponse, status_code=201)
async def create_connection(
    request: Request,
    background_tasks: BackgroundTasks,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user)
):
    connection, schema_file, proxy_user = await _parse_connection_request(
        request,
        current_user=current_user,
    )

    # Async query pattern
    stmt = select(Connection).where(
        Connection.connection_name == connection.connectionName,
        Connection.user_id == current_user.id
    )
    result = await db.execute(stmt)
    db_connection = result.scalar_one_or_none()
    
    if db_connection:
        raise HTTPException(status_code=400, detail="A connection with this name already exists for your account.")

    if proxy_user:
        if schema_file is None:
            raise HTTPException(status_code=400, detail="schema_file is required for Tres users.")
        new_connection = await _create_proxy_connection(
            connection=connection,
            schema_file=schema_file,
            db=db,
            current_user=current_user,
        )
        background_tasks.add_task(
            refresh_connection_table_preferences_for_user,
            new_connection.id,
            current_user.id,
        )
        return ConnectionResponse.from_orm(new_connection, permission="delete")

    document_file_locator = None
    persisted_host = connection.host
    persisted_database = connection.database
    if str(connection.type or "").lower() == DOCUMENT_CONNECTION_TYPE:
        document_file_locator = str(connection.host or connection.database or "").strip()
        stub = (document_file_locator or "document")[:255]
        persisted_host = stub
        persisted_database = stub

    new_connection = Connection(
        type=connection.type,
        connection_name=connection.connectionName,
        host=persisted_host,
        port=int(connection.port),
        database=persisted_database,
        username=connection.username,
        schema_name=connection.schemaName,
        ssl_mode=connection.ssl_mode or "prefer",
        is_read_only=1,
        statement_timeout_ms=connection.statement_timeout_ms if connection.statement_timeout_ms is not None else 30000,
        encrypted_password=encrypt_password(connection.password),
        user_id=current_user.id
    )
    _apply_connection_scope_fields(
        new_connection,
        current_user=current_user,
        visibility=connection.visibility,
    )
    
    if connection.role_permissions:
        new_connection.set_role_permissions(connection.role_permissions)
    
    db.add(new_connection)
    await db.flush()
    from metakb.lifecycle.events import enqueue_connection_created

    await enqueue_connection_created(db, new_connection)
    await db.commit()
    await db.refresh(new_connection)

    from metakb.lifecycle.kick_drain import schedule_metakb_outbox_drain

    schedule_metakb_outbox_drain(background_tasks, connection=new_connection)

    if str(new_connection.type or "").lower() in FILE_SOURCE_CONNECTION_TYPES:
        await _refresh_file_source_connection(
            db=db,
            connection=new_connection,
            current_user=current_user,
        )
        await db.refresh(new_connection)
        return ConnectionResponse.from_orm(new_connection, permission="delete")

    if str(new_connection.type or "").lower() == DOCUMENT_CONNECTION_TYPE:
        from document_intelligence import ingest as doc_ingest

        company_code = getattr(current_user, "company_id", None) or new_connection.company_code
        if not company_code:
            raise HTTPException(status_code=400, detail="User company_id is required for document ingest.")
        try:
            await doc_ingest.enqueue_ingest_for_connection(
                db,
                connection=new_connection,
                company_code=str(company_code),
                user_id=current_user.id,
                file_locator=document_file_locator
                or str(new_connection.host or new_connection.database or ""),
                filename=doc_ingest.resolve_document_ingest_filename(
                    explicit=connection.document_filename,
                    file_locator=document_file_locator
                    or str(new_connection.host or new_connection.database or ""),
                ),
            )
        except ValueError as exc:
            await db.delete(new_connection)
            await db.commit()
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        await db.refresh(new_connection)
        await doc_ingest.attach_document_ingest_fields(db, [new_connection])
        return ConnectionResponse.from_orm(new_connection, permission="delete")
    
    try:
        connection_details = _connection_datasource_details(new_connection)
        
        if await connection_pool.establish_connection(new_connection.id, connection_details):
            probe_ok, _probe_error = await probe_connection_for_refresh(new_connection)
            if probe_ok:
                await record_connection_refresh_success(
                    db,
                    new_connection.id,
                    redis_client=redis_manager.redis_client,
                    enqueue_metakb_reconnect=False,
                )
                print(f"Successfully established connection for {new_connection.connection_name}")
                pool_info = connection_pool.pools.get(new_connection.id)
                if pool_info:
                    background_tasks.add_task(
                        warm_schema_cache,
                        new_connection.id,
                        pool_info["pool"],
                        new_connection.type,
                        getattr(new_connection, "schema_name", None),
                        current_user.id,
                    )
                await dispatch_connection_schema_refresh(
                    connection_id=new_connection.id,
                    connection_user_id=current_user.id,
                    requested_by_user_id=current_user.id,
                )
            else:
                await record_connection_refresh_failure(
                    db,
                    new_connection.id,
                    _probe_error or "could not connect to source (create probe failed)",
                    redis_client=redis_manager.redis_client,
                )
                print(f"Probe failed for {new_connection.connection_name}")
        else:
            await record_connection_refresh_failure(
                db,
                new_connection.id,
                "could not connect to source (create establish failed)",
                redis_client=redis_manager.redis_client,
            )
            print(f"Failed to establish connection for {new_connection.connection_name}")
        await db.refresh(new_connection)
    except MavenDBAccessRestrictedError:
        raise
    except Exception as e:
        print(f"Error establishing connection: {sanitize_error_message(e)}")
        try:
            await record_connection_refresh_failure(
                db,
                new_connection.id,
                "could not connect to source (create error)",
                redis_client=redis_manager.redis_client,
            )
            await db.refresh(new_connection)
        except Exception:
            pass
    
    return ConnectionResponse.from_orm(new_connection, permission="delete")

@router.put("/connections/{connection_id:int}", response_model=ConnectionResponse)
async def update_connection(
    connection_id: int,
    request: Request,
    background_tasks: BackgroundTasks,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user)
):
    connection, schema_file, proxy_user = await _parse_connection_request(
        request,
        current_user=current_user,
    )

    # Get the existing connection
    stmt = select(Connection).where(
        Connection.id == connection_id,
        Connection.user_id == current_user.id
    )
    result = await db.execute(stmt)
    db_connection = result.scalar_one_or_none()
    
    if not db_connection:
        raise HTTPException(
            status_code=404,
            detail="Connection not found or you don't have permission to edit it."
        )
    
    # Check if the new name conflicts with another connection
    if connection.connectionName != db_connection.connection_name:
        conflict_stmt = select(Connection).where(
            Connection.connection_name == connection.connectionName,
            Connection.user_id == current_user.id,
            Connection.id != connection_id
        )
        conflict_result = await db.execute(conflict_stmt)
        existing_connection = conflict_result.scalar_one_or_none()
        
        if existing_connection:
            raise HTTPException(
                status_code=400,
                detail="A connection with this name already exists for your account."
            )

    if proxy_user or is_remote_query_proxy_connection(db_connection):
        await _update_proxy_connection(
            db_connection=db_connection,
            connection=connection,
            schema_file=schema_file,
            db=db,
            current_user=current_user,
        )
        return ConnectionResponse.from_orm(db_connection, permission='delete')
    
    # Update the connection
    from metakb.lifecycle.events import enqueue_connection_update_events
    from metakb.storage.identity import connection_snapshot

    before_snapshot = connection_snapshot(db_connection)
    db_connection.type = connection.type
    db_connection.connection_name = connection.connectionName
    db_connection.host = connection.host
    db_connection.port = int(connection.port)
    db_connection.database = connection.database
    if _is_document_connection(db_connection) or str(connection.type or "").lower() == DOCUMENT_CONNECTION_TYPE:
        db_connection.host = str(db_connection.host or "")[:255]
        db_connection.database = str(db_connection.database or "")[:255]
    db_connection.username = connection.username
    db_connection.schema_name = connection.schemaName
    db_connection.ssl_mode = connection.ssl_mode or "prefer"
    db_connection.is_read_only = 1
    db_connection.statement_timeout_ms = connection.statement_timeout_ms if connection.statement_timeout_ms is not None else 30000
    
    if connection.role_permissions is not None:
        db_connection.set_role_permissions(connection.role_permissions)

    db_connection.company_code = getattr(current_user, "company_id", None) or db_connection.company_code
    db_connection.visibility = _normalize_connection_visibility(
        connection.visibility,
        current_user=current_user,
    )
    
    # Only update password if a new one is provided
    if connection.password:
        db_connection.encrypted_password = encrypt_password(connection.password)

    await enqueue_connection_update_events(
        db,
        db_connection,
        before_snapshot,
        password_changed=bool(connection.password),
    )
    await db.commit()
    await db.refresh(db_connection)

    from metakb.lifecycle.kick_drain import schedule_metakb_outbox_drain

    schedule_metakb_outbox_drain(background_tasks, connection=db_connection)

    # Invalidate Redis schema cache — the DB connection or schema may have changed.
    # Then re-establish the pool and re-warm so the next KB run gets fresh schema.
    await invalidate_table_names_cache(connection_id, current_user.id)
    await invalidate_table_schema_cache(connection_id, current_user.id)
    await invalidate_table_names_cache(connection_id)
    await invalidate_table_schema_cache(connection_id)

    if str(db_connection.type or "").lower() in FILE_SOURCE_CONNECTION_TYPES:
        await _refresh_file_source_connection(
            db=db,
            connection=db_connection,
            current_user=current_user,
        )
        await db.refresh(db_connection)
        return ConnectionResponse.from_orm(db_connection, permission='delete')

    if _is_document_connection(db_connection):
        from document_intelligence import ingest as doc_ingest

        await doc_ingest.attach_document_ingest_fields(db, [db_connection])
        return ConnectionResponse.from_orm(db_connection, permission='delete')

    try:
        await connection_pool.close_connection(connection_id)
        connection_details = _connection_datasource_details(db_connection)
        if await connection_pool.establish_connection(connection_id, connection_details):
            probe_ok, probe_error = await probe_connection_for_refresh(db_connection)
            if probe_ok:
                await record_connection_refresh_success(
                    db,
                    connection_id,
                    redis_client=redis_manager.redis_client,
                )
            else:
                await record_connection_refresh_failure(
                    db,
                    connection_id,
                    probe_error or "could not connect to source (update probe failed)",
                    redis_client=redis_manager.redis_client,
                )
            pool_info = connection_pool.pools.get(connection_id)
            if pool_info and probe_ok:
                background_tasks.add_task(
                    warm_schema_cache,
                    connection_id,
                    pool_info["pool"],
                    db_connection.type,
                    getattr(db_connection, "schema_name", None),
                    current_user.id,
                )
                await dispatch_connection_schema_refresh(
                    connection_id=db_connection.id,
                    connection_user_id=db_connection.user_id,
                    requested_by_user_id=current_user.id,
                )
        else:
            await record_connection_refresh_failure(
                db,
                connection_id,
                "could not connect to source (update establish failed)",
                redis_client=redis_manager.redis_client,
            )
    except MavenDBAccessRestrictedError:
        raise
    except Exception as _pool_exc:
        print(f"⚠️  Pool refresh after connection update failed (non-fatal): {_pool_exc}")

    await _resync_spicepod_if_grouped(db, connection_id)
    return ConnectionResponse.from_orm(db_connection, permission='delete')


async def _resync_spicepod_force(db: AsyncSession) -> None:
    """Rebuild the shared spice pod unconditionally.

    Used after a connection is deleted: the membership rows are already
    gone, so the "is it still grouped?" check would skip the rebuild and
    the pod would keep serving the deleted connection's datasets.
    """
    try:
        from services.connection_groups.spice_sync import sync_runtime_spicepod_safe
        from services.spice_client import spice_enabled

        if not spice_enabled():
            return
        result = await sync_runtime_spicepod_safe(db)
        logger.info(
            "spicepod resync after connection delete status=%s datasets=%s",
            result.get("status"),
            result.get("datasets"),
        )
    except Exception as exc:
        logger.warning("spicepod resync after connection delete failed: %s", exc)


async def _resync_spicepod_if_grouped(db: AsyncSession, connection_id: int) -> None:
    """Host/credential edits must reach Spice; the spicepod embeds both."""
    try:
        from models import ConnectionGroupMember
        from services.connection_groups.spice_sync import sync_runtime_spicepod_safe
        from services.spice_client import spice_enabled

        if not spice_enabled():
            return
        grouped = (
            await db.execute(
                select(ConnectionGroupMember.id).where(ConnectionGroupMember.connection_id == connection_id).limit(1)
            )
        ).scalar_one_or_none()
        if grouped is None:
            return
        result = await sync_runtime_spicepod_safe(db)
        logger.info(
            "spicepod resync after connection update connection_id=%s status=%s datasets=%s",
            connection_id,
            result.get("status"),
            result.get("datasets"),
        )
    except Exception as exc:
        logger.warning("spicepod resync after connection update failed connection_id=%s: %s", connection_id, exc)

@router.put("/connections/{connection_id:int}/schedule")
async def update_connection_schedule(
    connection_id: int,
    schedule: ConnectionScheduleRequest,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user)
):
    """Update the refresh schedule for a specific connection."""
    stmt = select(Connection).where(
        Connection.id == connection_id, 
        Connection.user_id == current_user.id
    )
    result = await db.execute(stmt)
    connection = result.scalar_one_or_none()
    
    if not connection:
        raise HTTPException(status_code=404, detail="Connection not found")

    # Update frequency
    try:
         # Ensure schedule.frequency is a valid enum member if it comes as string
         # Schema validation should handle this, but explicit check doesn't hurt if passed as value
         freq_value = schedule.frequency.value if hasattr(schedule.frequency, 'value') else schedule.frequency
         connection.refresh_frequency = freq_value
    except Exception:
         connection.refresh_frequency = RefreshFrequency.MANUAL.value

    # Calculate next run time immediately
    now = datetime.now()
    if connection.refresh_frequency == RefreshFrequency.MANUAL.value:
        connection.next_refresh_at = None
    else:
        try:
            minutes = int(connection.refresh_frequency)
            connection.next_refresh_at = now + timedelta(minutes=minutes)
        except ValueError:
            connection.next_refresh_at = None 

    await db.commit()
    
    return {
        "status": "success", 
        "connection_id": connection.id,
        "frequency": connection.refresh_frequency, 
        "next_refresh_at": connection.next_refresh_at
    }

@router.get("/connections", response_model=List[ConnectionResponse])
async def get_all_connections(
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
    owned_only: bool = Query(False, description="If true, return only connections owned by the current user (ignores admin privilege)."),
    company_code: Optional[str] = Query(
        None,
        description="Optional company scope for superadmins. Other users are restricted to their authenticated company.",
    ),
):
    """
    Get all connections the user has access to.
    Includes: Owned, company-shared, role-shared, user grants, and dashboard-inherited access.
    Also appends active connection groups as synthetic rows with type=\"group\" so chat
    pickers can use a single endpoint.
    Pass ?owned_only=true to scope results to only the current user's own connections
    (useful for chat/query pickers where you don't want to see all users' connections).
    """
    requested_company_code = company_code.strip() if company_code else None
    if requested_company_code and not current_user.is_superadmin():
        authenticated_company_code = getattr(current_user, "company_id", None)
        if requested_company_code != authenticated_company_code:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Cannot list connections for another company",
            )

    connections = await _list_accessible_connections(
        db=db,
        current_user=current_user,
        owned_only=owned_only,
        company_code=requested_company_code,
    )
    groups = await _list_active_groups_as_connections(db=db, current_user=current_user)
    return [*connections, *groups]


@router.get("/connections/shared", response_model=List[ConnectionResponse])
async def get_shared_connections(
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Get connections shared with the current user (not owned by them)."""
    stmt = (
        select(Connection)
        .where(
            Connection.is_deleted == 0,
            Connection.user_id != current_user.id,
        )
        .order_by(Connection.connection_name.asc(), Connection.id.asc())
    )
    if current_user.company_id and not current_user.is_superadmin():
        stmt = stmt.where(Connection.company_code == current_user.company_id)

    connections = (await db.execute(stmt)).scalars().all()
    shared: List[ConnectionResponse] = []
    for conn in connections:
        perm = await calculate_connection_permission(current_user, conn, db)
        if perm:
            shared.append(
                ConnectionResponse.from_orm(conn, permission=perm, is_shared=True)
            )
    return shared


@router.put("/connections/{connection_id:int}/permissions")
async def update_connection_permissions(
    connection_id: int,
    request: UpdateConnectionPermissionsRequest,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Update connection sharing settings. Owner or same-company admin only."""
    stmt = select(Connection).where(
        Connection.id == connection_id,
        Connection.is_deleted == 0,
    )
    connection = (await db.execute(stmt)).scalar_one_or_none()
    if not connection:
        raise HTTPException(status_code=404, detail="Connection not found")

    permission = await calculate_connection_permission(current_user, connection, db)
    if permission != "delete":
        raise HTTPException(status_code=403, detail="Only owner or admin can modify permissions")

    from routers.rbac import PROTECTED_PLATFORM_ROLES

    if request.role_permissions:
        for role in request.role_permissions:
            normalized = role.lower().strip()
            if normalized in PROTECTED_PLATFORM_ROLES:
                raise HTTPException(
                    status_code=403,
                    detail=f"The '{normalized}' role cannot be used as a connection permission.",
                )

    connection.set_role_permissions(request.role_permissions)
    connection.visibility = _normalize_connection_visibility(
        request.visibility,
        current_user=current_user,
    )
    connection.set_user_permissions(request.user_permissions)

    if request.role_permissions:
        from utils.role_scope import register_company_roles

        await register_company_roles(
            db,
            company_code=connection.company_code or current_user.company_id,
            role_names=request.role_permissions,
        )

    await db.commit()
    await db.refresh(connection)

    return {
        "message": "Permissions updated",
        "connection_id": connection_id,
        "role_permissions": connection.get_role_permissions(),
        "visibility": connection.visibility,
        "user_permissions": connection.get_user_permissions(),
    }

@router.post("/establish-connections")
async def establish_user_connections(
    background_tasks: BackgroundTasks,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user)
):
    """
    Establish persistent connections for ALL connections the user has access to.
    Includes: Owned, Role-shared, and Inherited via Dashboard Edit/Delete rights.
    """
    try:
        # Only establish pools for connections OWNED by the current user.
        # Previously, admins fetched ALL connections in the system which could
        # exhaust the remote DB's max_connections limit.
        stmt_owned = select(Connection).where(Connection.user_id == current_user.id)
        res_owned = await db.execute(stmt_owned)
        owned_connections = res_owned.scalars().all()

        # --- Establish pools for owned connections ---
        established_connections = []
        failed_connections = []

        for connection in owned_connections:
            if is_remote_query_proxy_connection(connection):
                probe_ok, _probe_error = await probe_connection_for_refresh(connection)
                if probe_ok:
                    await record_connection_refresh_success(
                        db,
                        connection.id,
                        redis_client=redis_manager.redis_client,
                    )
                    established_connections.append({
                        "id": connection.id,
                        "connection_name": connection.connection_name,
                        "type": connection.type
                    })
                    background_tasks.add_task(
                        refresh_connection_table_preferences_for_user,
                        connection.id,
                        current_user.id,
                    )
                else:
                    await record_connection_refresh_failure(
                        db,
                        connection.id,
                        _probe_error
                        or "could not connect to source (proxy establish probe failed)",
                        redis_client=redis_manager.redis_client,
                    )
                    failed_connections.append({
                        "id": connection.id,
                        "connection_name": connection.connection_name,
                        "type": connection.type,
                        "error": "Proxy unavailable",
                    })
                continue

            connection_details = {
                "type": connection.type,
                "host": connection.host,
                "port": connection.port,
                "database": connection.database,
                "username": connection.username,
                "encrypted_password": connection.encrypted_password
            }

            success = await connection_pool.establish_connection(
                connection.id,
                connection_details
            )

            if success:
                # The persisted legacy column is camelCase.  Assigning the
                # snake_case response field only creates a transient Python
                # attribute, leaving the database health flag stale.
                connection.isConnected = 1
                established_connections.append({
                    "id": connection.id,
                    "connection_name": connection.connection_name,
                    "type": connection.type
                })
                # Warm the schema cache in the background for each successful connection
                pool_info = connection_pool.pools.get(connection.id)
                if pool_info:
                    background_tasks.add_task(
                        warm_schema_cache,
                        connection.id,
                        pool_info["pool"],
                        connection.type,
                        getattr(connection, "schema_name", None),
                        current_user.id,
                    )
                background_tasks.add_task(
                    refresh_connection_table_preferences_for_user,
                    connection.id,
                    current_user.id,
                )
            else:
                connection.isConnected = 0
                failed_connections.append({
                    "id": connection.id,
                    "connection_name": connection.connection_name,
                    "type": connection.type
                })

        await db.commit()

        return {
            "success": True,
            "message": f"Established {len(established_connections)} connections, {len(failed_connections)} failed",
            "established_connections": established_connections,
            "failed_connections": failed_connections
        }

    except MavenDBAccessRestrictedError:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Failed to establish connections: {str(e)}")
    
@router.get("/connection-status/{connection_id}")
async def get_connection_status(
    connection_id: int,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user)
):
    """Checks if a connection pool for a specific connection_id has been established. This is a non-blocking check."""
    # 1. Verify the user has access to the connection
    stmt = select(Connection).where(Connection.id == connection_id)
    result = await db.execute(stmt)
    connection = result.scalar_one_or_none()
    
    if not connection:
        raise HTTPException(status_code=404, detail="Connection not found")
        
    permission = await calculate_connection_permission(current_user, connection, db)
    if not permission:
        raise HTTPException(
            status_code=403,
            detail="Access denied. You don't have permission to view this connection."
        )
    
    # 2. Check if a pool exists for this connection ID in the manager.
    pool_exists = connection_id in connection_pool.pools
    
    if pool_exists:
        # The pool itself handles internal health checks
        pool_info = connection_pool.pools[connection_id]
        # A pool is only registered after a real connection succeeded, so
        # "connected" means authenticated and reachable. Older pools that
        # predate the verification step are reported as "pool_created" so
        # the UI does not claim more than is known.
        verified = bool(pool_info.get("verified"))
        return {
            "connection_id": connection_id,
            "connection_name": connection.connection_name,
            "status": "connected" if verified else "pool_created",
            "verified": verified,
            "type": pool_info.get("type")
        }
    else:
        # If no pool exists, it's not connected.
        return {
            "connection_id": connection_id,
            "connection_name": connection.connection_name,
            "status": "not_connected",
            "type": connection.type
        }

@router.get(
    "/connections/{connection_id:int}/health",
    response_model=ConnectionHealthResponse,
)
async def get_connection_health(
    connection_id: int,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Return durable chart-refresh health for a connection (tenant-scoped)."""
    stmt = select(Connection).where(
        Connection.id == connection_id,
        Connection.is_deleted == 0,
    )
    result = await db.execute(stmt)
    connection = result.scalar_one_or_none()
    if not connection:
        raise HTTPException(status_code=404, detail="Connection not found")

    permission = await calculate_connection_permission(current_user, connection, db)
    if not permission:
        raise HTTPException(status_code=403, detail="Access denied")

    can_manage = permission == "delete"
    return ConnectionHealthResponse(
        **connection_health_payload(connection, can_manage=can_manage)
    )


@router.post(
    "/connections/{connection_id:int}/test",
    response_model=ConnectionHealthTestResponse,
)
async def test_saved_connection_health(
    connection_id: int,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Run one connector health probe and persist sanitized durable state."""
    stmt = select(Connection).where(
        Connection.id == connection_id,
        Connection.is_deleted == 0,
    )
    result = await db.execute(stmt)
    connection = result.scalar_one_or_none()
    if not connection:
        raise HTTPException(status_code=404, detail="Connection not found")

    permission = await calculate_connection_permission(current_user, connection, db)
    if permission != "delete":
        raise HTTPException(
            status_code=403,
            detail="Only owners and admins can test this connection.",
        )

    probe_ok, _probe_error = await probe_connection_for_refresh(connection)
    if probe_ok:
        connection = await record_connection_refresh_success(
            db,
            connection_id,
            redis_client=redis_manager.redis_client,
        )
        message = "Connection healthy"
    else:
        connection = await record_connection_refresh_failure(
            db,
            connection_id,
            _probe_error or "could not connect to source (health test failed)",
            redis_client=redis_manager.redis_client,
        )
        message = "Health test failed"

    # Reload for response if helper returned None (should not for owned rows).
    if connection is None:
        result = await db.execute(
            select(Connection).where(Connection.id == connection_id)
        )
        connection = result.scalar_one()

    return ConnectionHealthTestResponse(
        success=probe_ok,
        message=message,
        health=ConnectionHealthResponse(
            **connection_health_payload(connection, can_manage=True)
        ),
    )


@router.post(
    "/connections/{connection_id:int}/refresh/pause",
    response_model=ConnectionHealthResponse,
)
async def pause_connection_chart_refresh(
    connection_id: int,
    body: ConnectionRefreshPauseRequest,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Manually pause automatic chart refresh for a connection."""
    stmt = select(Connection).where(
        Connection.id == connection_id,
        Connection.is_deleted == 0,
    )
    result = await db.execute(stmt)
    connection = result.scalar_one_or_none()
    if not connection:
        raise HTTPException(status_code=404, detail="Connection not found")

    permission = await calculate_connection_permission(current_user, connection, db)
    if permission != "delete":
        raise HTTPException(
            status_code=403,
            detail="Only owners and admins can pause refresh.",
        )

    connection = await pause_connection_refresh(
        db,
        connection_id,
        redis_client=redis_manager.redis_client,
        reason_safe=body.reason or "Refresh paused by administrator",
    )
    return ConnectionHealthResponse(
        **connection_health_payload(connection, can_manage=True)
    )


@router.post(
    "/connections/{connection_id:int}/refresh/resume",
    response_model=ConnectionHealthTestResponse,
)
async def resume_connection_chart_refresh(
    connection_id: int,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Resume refresh only after a successful health probe; enqueue due charts once."""
    stmt = select(Connection).where(
        Connection.id == connection_id,
        Connection.is_deleted == 0,
    )
    result = await db.execute(stmt)
    connection = result.scalar_one_or_none()
    if not connection:
        raise HTTPException(status_code=404, detail="Connection not found")

    permission = await calculate_connection_permission(current_user, connection, db)
    if permission != "delete":
        raise HTTPException(
            status_code=403,
            detail="Only owners and admins can resume refresh.",
        )

    connection, success, message = await resume_connection_refresh(
        db,
        connection_id,
        redis_client=redis_manager.redis_client,
        require_healthy_probe=True,
    )
    if connection is None:
        raise HTTPException(status_code=404, detail="Connection not found")

    if success:
        chart_result = await db.execute(
            select(Chart.id).where(Chart.connection_id == connection_id)
        )
        chart_ids = list(chart_result.scalars().all())
        # Schedule eligible charts once after resume (deduped by dispatch lock).
        await asyncio.gather(
            *(
                dispatch_chart_refresh(chart_id, connection_id=connection_id)
                for chart_id in chart_ids
            ),
            return_exceptions=True,
        )

    return ConnectionHealthTestResponse(
        success=success,
        message=message,
        health=ConnectionHealthResponse(
            **connection_health_payload(connection, can_manage=True)
        ),
    )


@router.get("/all-connection-statuses")
async def get_all_connection_statuses(
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user)
):
    """Gets the status of all connection pools for the current user by checking if a pool has been initialized in the manager. This is a non-blocking check."""
    # 1. Get all connections for the current user from the main database.
    stmt = select(Connection).where(Connection.user_id == current_user.id)
    result = await db.execute(stmt)
    user_connections = result.scalars().all()
    
    statuses = []
    connected_count = 0
    
    # 2. Iterate through each connection and check for its pool's existence.
    for connection in user_connections:
        pool_exists = connection.id in connection_pool.pools
        
        status_entry = {
            "connection_id": connection.id,
            "connection_name": connection.connection_name,
            "status": "connected" if pool_exists else "not_connected",
            "type": connection.type
        }
        
        if pool_exists:
            connected_count += 1
        
        statuses.append(status_entry)
    
    # 3. Return the compiled list of statuses.
    return {
        "statuses": statuses,
        "total_connections": len(statuses),
        "connected_count": connected_count
    }

@router.delete("/close-connection/{connection_id}")
async def close_connection(
    connection_id: int,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user)
):
    """Close a specific connection from the pool."""
    stmt = select(Connection).where(Connection.id == connection_id)
    result = await db.execute(stmt)
    connection = result.scalar_one_or_none()
    
    if not connection:
        raise HTTPException(status_code=404, detail="Connection not found")
        
    permission = await calculate_connection_permission(current_user, connection, db)
    # Only owners/admins can close or delete (for now, keeping it restricted to delete perm)
    if permission != 'delete':
        raise HTTPException(
            status_code=403,
            detail="Insufficient permissions to manage this connection."
        )
    
    await connection_pool.close_connection(connection_id)
    connection = await pause_connection_refresh(
        db,
        connection_id,
        redis_client=redis_manager.redis_client,
        reason_safe="Connection closed by administrator",
    )
    
    return {
        "success": True,
        "message": (
            f"Connection '{connection.connection_name}' closed and automatic "
            "refresh paused successfully"
        ),
        "health": connection_health_payload(connection, can_manage=True),
    }

@router.delete("/connections/{connection_id:int}")
async def delete_connection(
    connection_id: int,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user)
):
    """
    Soft-delete a connection.
    The connection row is marked as deleted (is_deleted=1) but is NOT physically removed.
    All charts linked to this connection are frozen (is_frozen=1): they keep their last
    cached data but can never be refreshed again.
    Dashboards and reports that display those charts will still show the last snapshot.
    The connection can be recovered by an admin later if needed.
    """
    stmt = select(Connection).where(
        Connection.id == connection_id,
        Connection.user_id == current_user.id,
        Connection.is_deleted == 0
    )
    result = await db.execute(stmt)
    connection = result.scalar_one_or_none()
    
    if not connection:
        raise HTTPException(
            status_code=404,
            detail="Connection not found or you don't have permission to delete it."
        )

    affected_connection_ids = _resolve_connection_delete_scope_ids(
        current_user=current_user,
        target_connection=connection,
        candidate_connections=[],
        owner_company_by_user_id={},
    )
    
    # Delete associated S3 object(s) for excel sources.
    # Note: connections store the file URL in `host`/`database`.
    try:
        connections_for_s3_stmt = select(Connection).where(Connection.id.in_(affected_connection_ids))
        connections_for_s3 = (await db.execute(connections_for_s3_stmt)).scalars().all()
        s3_keys: set[str] = set()
        for c in connections_for_s3:
            ctype = (getattr(c, "type", "") or "").lower()
            if ctype == DOCUMENT_CONNECTION_TYPE:
                try:
                    from document_intelligence import ingest as doc_ingest

                    company_code = (
                        str(getattr(c, "company_code", None) or current_user.company_id or "")
                    )
                    if company_code:
                        await doc_ingest.cleanup_document_connection_artifacts(
                            db,
                            connection=c,
                            company_code=company_code,
                        )
                except Exception as e:
                    print(f"Document ingest cleanup failed for connection {c.id}: {e}")
                continue
            if ctype != "excel":
                continue
            file_url = (
                str(getattr(c, "host", "") or "").strip()
                or str(getattr(c, "database", "") or "").strip()
            )
            if not file_url.startswith(("http://", "https://")):
                continue
            try:
                s3_keys.add(extract_s3_key_from_url(file_url))
            except Exception:
                continue

        for file_key in s3_keys:
            try:
                await delete_company_document_from_s3(file_key)
            except Exception as e:
                print(f"Failed to delete S3 object {file_key}: {e}")
    except Exception as e:
        # Don't block connection deletion if S3 cleanup fails.
        print(f"S3 cleanup skipped due to error: {e}")

    # 1. Close & remove from in-memory pool (no more live queries)
    for affected_connection_id in affected_connection_ids:
        try:
            await connection_pool.close_connection(affected_connection_id)
        except Exception as e:
            print(f"Error closing connection pool for {affected_connection_id}: {e}")
    
    # 2. Freeze all charts linked to the affected connection(s)
    await db.execute(
        update(Chart)
        .where(Chart.connection_id.in_(affected_connection_ids))
        .values(
            is_frozen=1,
            is_high_priority=0   # remove from fast-lane refresh
        )
    )

    cleanup_rows = (
        await db.execute(
            select(Connection.id, Connection.company_code).where(
                Connection.id.in_(affected_connection_ids)
            )
        )
    ).all()

    from metakb.lifecycle.events import enqueue_connection_deleted

    connections_for_outbox = (
        await db.execute(select(Connection).where(Connection.id.in_(affected_connection_ids)))
    ).scalars().all()
    for conn in connections_for_outbox:
        await enqueue_connection_deleted(db, conn)

    # 3. Soft-delete the affected connection(s)
    await db.execute(
        update(Connection)
        .where(Connection.id.in_(affected_connection_ids))
        .values(
            is_deleted=1,
            next_refresh_at=None,
            isConnected=0,
        )
    )

    # 3a. Note which of the deleted connections were group members.
    #
    # The membership rows are removed below, so this has to be captured
    # first -- otherwise the spice pod resync would find no membership and
    # skip, leaving the deleted connection's datasets in the shared pod.
    was_grouped: list[int] = []
    try:
        from models import ConnectionGroupMember

        grouped_rows = (
            await db.execute(
                select(ConnectionGroupMember.connection_id).where(
                    ConnectionGroupMember.connection_id.in_(affected_connection_ids)
                )
            )
        ).scalars().all()
        was_grouped = [int(cid) for cid in grouped_rows]
    except Exception as exc:  # noqa: BLE001
        logger.warning(
            "[connections] could not read group membership before delete: %s", exc
        )

    # 3b. Drop the connection's group memberships and join edges.
    #
    # The schema relies on `ON DELETE CASCADE` for this, but the application
    # soft-deletes connections, so the cascade never fires. Without this the
    # group kept listing a member it can no longer query, and the join edges
    # kept pointing at a deleted connection.
    try:
        from models import ConnectionGroupJoinEdge, ConnectionGroupMember

        await db.execute(
            delete(ConnectionGroupMember).where(
                ConnectionGroupMember.connection_id.in_(affected_connection_ids)
            )
        )
        await db.execute(
            delete(ConnectionGroupJoinEdge).where(
                ConnectionGroupJoinEdge.from_connection_id.in_(affected_connection_ids)
                | ConnectionGroupJoinEdge.to_connection_id.in_(affected_connection_ids)
            )
        )
    except Exception as exc:  # noqa: BLE001
        # Cleanup must not block the delete; the group query path also skips
        # deleted connections, so a stale row degrades rather than breaks.
        logger.warning(
            "[connections] group membership cleanup failed for %s: %s",
            affected_connection_ids,
            exc,
        )

    await db.commit()

    # Rebuild the shared spice pod so the deleted connection's datasets stop
    # being served. The pod is a global artefact built from every group, so
    # without this it kept exposing a deleted connection's tables.
    #
    # The membership rows are already gone, so the resync is driven by the
    # membership state captured before the cleanup.
    for deleted_connection_id in was_grouped:
        await _resync_spicepod_force(db)

    try:
        from knowledge_base.storage.qdrant_kb_store import delete_kb_values_by_connection

        for deleted_connection_id, scoped_company_code in cleanup_rows:
            company_code = str(scoped_company_code or current_user.company_id or "")
            if company_code:
                await delete_kb_values_by_connection(
                    company_code,
                    str(deleted_connection_id),
                )
    except Exception:
        logger.warning(
            "Failed to clean sampled KB values for deleted connections %s",
            affected_connection_ids,
            exc_info=True,
        )

    if len(affected_connection_ids) > 1:
        return {
            "success": True,
            "message": (
                f"Connection '{connection.connection_name}' has been soft-deleted across {len(affected_connection_ids)} "
                "matching company connections. All linked charts are frozen and will continue showing "
                "their last cached data. No further refreshes will occur."
            ),
            "affected_connection_ids": affected_connection_ids,
        }

    return {
        "success": True,
        "message": (
            f"Connection '{connection.connection_name}' has been soft-deleted. "
            "All linked charts are frozen and will continue showing their last cached data. "
            "No further refreshes will occur."
        ),
        "affected_connection_ids": affected_connection_ids,
    }

@router.post("/reconnect-connection/{connection_id}")
async def reconnect_connection(
    connection_id: int,
    background_tasks: BackgroundTasks,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user)
):
    '''Re-establish a specific connection'''
    stmt = select(Connection).where(Connection.id == connection_id)
    result = await db.execute(stmt)
    connection = result.scalar_one_or_none()
    
    if not connection:
        raise HTTPException(status_code=404, detail="Connection not found")
        
    permission = await calculate_connection_permission(current_user, connection, db)
    if permission != 'delete':
        raise HTTPException(
            status_code=403,
            detail="Only owners and admins can reconnect or re-establish connections."
        )
    
    try:
        await connection_pool.close_connection(connection_id)
        
        connection_details = {
            "type": connection.type,
            "host": connection.host,
            "port": connection.port,
            "database": connection.database,
            "username": connection.username,
            "encrypted_password": connection.encrypted_password
        }
        
        success = await connection_pool.establish_connection(
            connection_id,
            connection_details
        )
        
        if success:
            probe_ok, _probe_error = await probe_connection_for_refresh(connection)
            if probe_ok:
                await record_connection_refresh_success(
                    db,
                    connection_id,
                    redis_client=redis_manager.redis_client,
                )
            else:
                await record_connection_refresh_failure(
                    db,
                    connection_id,
                    _probe_error
                    or "could not connect to source (reconnect probe failed)",
                    redis_client=redis_manager.redis_client,
                )
                return {
                    "success": False,
                    "message": (
                        f"Failed to verify connection "
                        f"'{connection.connection_name}' after reconnect"
                    ),
                    "status": "not_connected",
                }
            # Warm the schema cache in the background after reconnect
            pool_info = connection_pool.pools.get(connection_id)
            if pool_info:
                background_tasks.add_task(
                    warm_schema_cache,
                    connection_id,
                    pool_info["pool"],
                    connection.type,
                    getattr(connection, "schema_name", None),
                    current_user.id,
                )
            background_tasks.add_task(
                refresh_connection_table_preferences_for_user,
                connection.id,
                current_user.id,
            )
            return {
                "success": True,
                "message": f"Connection '{connection.connection_name}' re-established successfully",
                "status": "connected"
            }
        else:
            await record_connection_refresh_failure(
                db,
                connection_id,
                "could not connect to source (reconnect failed)",
                redis_client=redis_manager.redis_client,
            )
            return {
                "success": False,
                "message": f"Failed to re-establish connection '{connection.connection_name}'",
                "status": "not_connected"
            }
            
    except MavenDBAccessRestrictedError:
        raise
    except Exception as e:
        try:
            await record_connection_refresh_failure(
                db,
                connection_id,
                "could not connect to source (reconnect error)",
                redis_client=redis_manager.redis_client,
            )
        except Exception:
            connection.isConnected = 0
            await db.commit()
        raise HTTPException(
            status_code=500,
            detail=f"Error reconnecting: {sanitize_error_message(e, max_len=255)}",
        )

@router.get("/connections/{connection_id:int}", response_model=ConnectionResponse)
async def get_connection_by_id(
    connection_id: int,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user)
):
    """Get a specific connection by its ID."""
    stmt = select(Connection).where(
        Connection.id == connection_id,
        Connection.is_deleted == 0
    )
    result = await db.execute(stmt)
    connection = result.scalar_one_or_none()
    
    if not connection:
        raise HTTPException(status_code=404, detail="Connection not found")
    
    permission = await calculate_connection_permission(current_user, connection, db)
    if not permission:
        raise HTTPException(status_code=403, detail="Access denied")

    from document_intelligence import ingest as doc_ingest

    await doc_ingest.attach_document_ingest_fields(db, [connection])
    return ConnectionResponse.from_orm(connection, permission=permission)


@router.get(
    "/connections/{connection_id:int}/ingest-status",
    response_model=DocumentIngestStatusResponse,
)
async def get_document_connection_ingest_status(
    connection_id: int,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    from document_intelligence import ingest as doc_ingest

    connection = await _require_accessible_document_connection(
        db, connection_id=connection_id, current_user=current_user
    )
    company_code = str(getattr(connection, "company_code", None) or current_user.company_id or "")
    sidecar = await doc_ingest.get_document_connection_row(db, connection.id)
    doc_ingest.apply_document_ingest_overlay(connection, sidecar)
    jobs = []
    if company_code:
        jobs = await doc_ingest.get_jobs_for_connection(db, connection.id, company_code)
    return DocumentIngestStatusResponse(
        **doc_ingest.connection_ingest_status_dict(
            connection, sidecar=sidecar, jobs=jobs or None
        )
    )


@router.post(
    "/connections/{connection_id:int}/ingest/retry",
    response_model=DocumentIngestStatusResponse,
)
async def retry_document_connection_ingest(
    connection_id: int,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    from document_intelligence import ingest as doc_ingest

    connection = await _require_accessible_document_connection(
        db,
        connection_id=connection_id,
        current_user=current_user,
        require_write=True,
    )
    company_code = str(getattr(connection, "company_code", None) or current_user.company_id or "")
    if not company_code:
        raise HTTPException(status_code=400, detail="User company_id is required for document ingest.")

    sidecar = await doc_ingest.get_document_connection_row(db, connection.id)
    job = None
    job_id = sidecar.ingest_job_id if sidecar else None
    if job_id:
        job = await doc_ingest.get_job_for_company(db, str(job_id), company_code)
    if job is None:
        job = await doc_ingest.get_job_for_connection(db, connection.id, company_code)
    if job is None:
        raise HTTPException(status_code=404, detail="Ingest job not found for this connection.")

    try:
        await doc_ingest.retry_ingest(db, job_id=job.id, company_code=company_code)
    except doc_ingest.RetryNotAllowedError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    await db.refresh(connection)
    sidecar = await doc_ingest.get_document_connection_row(db, connection.id)
    doc_ingest.apply_document_ingest_overlay(connection, sidecar)
    jobs = await doc_ingest.get_jobs_for_connection(db, connection.id, company_code)
    return DocumentIngestStatusResponse(
        **doc_ingest.connection_ingest_status_dict(
            connection, sidecar=sidecar, jobs=jobs or None
        )
    )


@router.get(
    "/connections/{connection_id:int}/documents/{job_id}/content",
    summary="Serve one document of a multi-document connection.",
)
async def get_document_job_content(
    connection_id: int,
    job_id: str,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Stream the bytes of one document in a multi-document connection.

    A connection can hold several documents. The connection-scoped content
    endpoint can only serve the file stored on the connection row, so a
    citation that names "b.pdf p.4" was served file A's bytes -- the reader
    saw the wrong document with the cited page number and the cited
    passage's geometry painted on it.

    This endpoint is keyed on the ingest job, which is what a citation
    carries.
    """
    from services.s3_storage import extract_s3_key_from_url

    connection = await _require_accessible_document_connection(
        db, connection_id=connection_id, current_user=current_user
    )

    from document_intelligence import ingest as doc_ingest

    company_code = str(
        getattr(connection, "company_code", None) or current_user.company_id or ""
    )
    job = await doc_ingest.get_job_for_company(db, str(job_id), company_code)
    if job is None or int(getattr(job, "connection_id", 0) or 0) != int(connection.id):
        raise HTTPException(status_code=404, detail="Document not found.")

    file_url = getattr(job, "file_url", None) or getattr(job, "s3_key", None)
    if not file_url:
        raise HTTPException(status_code=404, detail="No document file for this job.")

    try:
        data = await _read_document_bytes(
            job,
            company_code=company_code,
            file_url=file_url,
        )
    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(status_code=500, detail=f"Failed to read document: {exc}") from exc

    return _document_content_response(
        data,
        file_url=file_url,
        filename=job.filename or connection.connection_name,
    )


def _figure_png_path(
    job,
    *,
    company_code: str,
    figure_id: str,
) -> Optional[Path]:
    """The stored PNG for one figure, or None when there is none.

    The figure id is used as a file name, so it is validated against a
    strict pattern before it is joined to the artifact directory: a
    traversal string must never escape the job's own folder.
    """
    from document_intelligence import ingest as doc_ingest

    if not re.fullmatch(r"[A-Za-z0-9._-]{1,120}", figure_id or ""):
        return None
    attempt = int(getattr(job, "attempt", 0) or 0)
    try:
        path = doc_ingest.resolve_contained(
            company_code,
            str(getattr(job, "id", "") or ""),
            f"a{attempt}",
            "figures",
            f"{figure_id}.png",
        )
    except Exception:  # noqa: BLE001 - an unusable path is simply "no figure"
        return None
    try:
        if not path.is_file() or path.stat().st_size <= 0:
            return None
    except OSError:
        return None
    return path


@router.get(
    "/connections/{connection_id:int}/documents/{job_id}/figures",
    summary="List the figures detected in one document.",
)
async def get_document_job_figures(
    connection_id: int,
    job_id: str,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """The figures found in a document, with their descriptions and page numbers.

    This is what the chat reads to decide which images to show next to an
    answer, and what the answer payload carries so a rendered message can
    reference the right figure.
    """
    from document_intelligence import ingest as doc_ingest

    connection = await _require_accessible_document_connection(
        db, connection_id=connection_id, current_user=current_user
    )
    company_code = str(
        getattr(connection, "company_code", None) or current_user.company_id or ""
    )
    job = await doc_ingest.get_job_for_company(db, str(job_id), company_code)
    if job is None or int(getattr(job, "connection_id", 0) or 0) != int(connection.id):
        raise HTTPException(status_code=404, detail="Document not found.")

    attempt = int(getattr(job, "attempt", 0) or 0)
    try:
        manifest_path = doc_ingest.resolve_contained(
            company_code, str(job.id), f"a{attempt}", "figures.json"
        )
    except Exception:  # noqa: BLE001
        manifest_path = None

    from document_intelligence.figures import load_figures_manifest

    manifest = load_figures_manifest(manifest_path) if manifest_path else {}
    figures = []
    for figure in manifest.get("figures") or []:
        if not isinstance(figure, dict):
            continue
        figure_id = str(figure.get("figure_id") or "")
        if not figure_id:
            continue
        figures.append(
            {
                **figure,
                "url": (
                    f"/connections/{int(connection.id)}/documents/{job.id}/figures/{figure_id}"
                ),
            }
        )
    return {
        "job_id": job.id,
        "connection_id": int(connection.id),
        "filename": job.filename,
        "figure_count": len(figures),
        "figures": figures,
    }


@router.get(
    "/connections/{connection_id:int}/documents/{job_id}/figures/{figure_id}",
    summary="Serve one detected figure as a PNG.",
)
async def get_document_job_figure_image(
    connection_id: int,
    job_id: str,
    figure_id: str,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """The PNG of one figure, cropped from the document page it was found on.

    The chat shows this next to the answer, so it must be the same
    authorisation as the document itself: a figure is part of the document,
    and serving it to a user who cannot read the document would leak its
    contents.
    """
    from document_intelligence import ingest as doc_ingest

    connection = await _require_accessible_document_connection(
        db, connection_id=connection_id, current_user=current_user
    )
    company_code = str(
        getattr(connection, "company_code", None) or current_user.company_id or ""
    )
    job = await doc_ingest.get_job_for_company(db, str(job_id), company_code)
    if job is None or int(getattr(job, "connection_id", 0) or 0) != int(connection.id):
        raise HTTPException(status_code=404, detail="Document not found.")

    path = _figure_png_path(job, company_code=company_code, figure_id=figure_id)
    if path is None:
        raise HTTPException(status_code=404, detail="Figure not found.")
    try:
        data = path.read_bytes()
    except OSError as exc:
        raise HTTPException(status_code=404, detail="Figure not found.") from exc

    etag = '"' + hashlib.sha256(data).hexdigest()[:32] + '"'
    return Response(
        content=data,
        media_type="image/png",
        headers={
            "X-Content-Type-Options": "nosniff",
            "ETag": etag,
            "Cache-Control": "private, max-age=0, must-revalidate",
        },
    )


@router.get(
    "/connections/{connection_id:int}/document-content",
    summary="Serve the uploaded document content for preview/viewing.",
)
async def get_document_connection_content(
    connection_id: int,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Stream the uploaded PDF/DOCX/XLSX bytes for the given document connection.

    The connection's `host`/`database` holds the S3 file URL returned at upload time.
    We extract the S3 key and stream the object back with the original content type.

    The ingest job for the connection is looked up so the local copy the ingest
    left behind can be served instead of a fresh S3 download.
    """
    from services.s3_storage import extract_s3_key_from_url

    connection = await _require_accessible_document_connection(
        db, connection_id=connection_id, current_user=current_user
    )

    file_url = getattr(connection, "host", None) or getattr(connection, "database", None)
    if not file_url:
        raise HTTPException(status_code=404, detail="No document file URL on this connection.")

    company_code = str(
        getattr(connection, "company_code", None) or current_user.company_id or ""
    )
    job = None
    try:
        from document_intelligence import ingest as doc_ingest

        job = await doc_ingest.get_job_for_connection(db, int(connection.id), company_code)
    except Exception:  # noqa: BLE001 - the local copy is an optimisation only
        job = None

    try:
        data = await _read_document_bytes(
            job,
            company_code=company_code,
            file_url=file_url,
            s3_key=extract_s3_key_from_url(file_url),
        )
    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(status_code=500, detail=f"Failed to read document: {exc}") from exc

    ext = Path(file_url).suffix.lower()
    content_type = {
        ".pdf": "application/pdf",
        ".docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
        ".xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        ".pptx": "application/vnd.openxmlformats-officedocument.presentationml.presentation",
        ".md": "text/markdown",
        ".markdown": "text/markdown",
        ".csv": "text/csv",
        ".txt": "text/plain",
    }.get(ext, "application/octet-stream")

    # A content-derived ETag. The client caches the downloaded blob, and
    # without a version it could keep serving a superseded document after
    # the file behind the connection changed.
    etag = '"' + hashlib.sha256(data).hexdigest()[:32] + '"'

    return StreamingResponse(
        iter([data]),
        media_type=content_type,
        headers={
            # The connection name is user-supplied and was interpolated raw,
            # so a name containing a quote or a newline could break out of
            # the header. Sanitised to a safe filename token.
            "Content-Disposition": (
                f'inline; filename="{_safe_content_filename(connection.connection_name)}"'
            ),
            "X-Content-Type-Options": "nosniff",
            "ETag": etag,
            "Cache-Control": "private, max-age=0, must-revalidate",
        },
    )


async def _read_document_bytes(
    job,
    *,
    company_code: str,
    file_url: str,
    s3_key: Optional[str] = None,
) -> bytes:
    """Read a document's bytes, preferring the local ingest copy.

    The ingest already downloaded the document to `<job>/a<N>/source<ext>`
    and that directory is a shared volume, so the bytes are usually right
    there. Reading them takes under 100 ms; fetching the same 15 MB from S3
    took 4-7 seconds, and the passage drawer cannot render a page until the
    whole document has arrived.

    Falls back to S3 whenever there is no usable local copy -- a document
    ingested before the copy was kept, a different file extension, or a
    local file that has since been removed.
    """
    from document_intelligence import ingest as doc_ingest

    if job is not None:
        local = doc_ingest.local_source_path(
            company_code,
            str(getattr(job, "id", "") or ""),
            int(getattr(job, "attempt", 0) or 0),
            filename=str(getattr(job, "filename", "") or ""),
        )
        if local is not None:
            try:
                return local.read_bytes()
            except OSError:
                # The local copy vanished or is unreadable: fall through to S3.
                pass

    from services.s3_storage import download_company_document_from_s3

    if not s3_key:
        s3_key = extract_s3_key_from_url(file_url)
    return await download_company_document_from_s3(s3_key)


def _document_content_response(
    data: bytes,
    *,
    file_url: str,
    filename: str,
):
    """Build the streaming response for a document's bytes."""
    ext = Path(file_url).suffix.lower()
    content_type = {
        ".pdf": "application/pdf",
        ".docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
        ".xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        ".pptx": "application/vnd.openxmlformats-officedocument.presentationml.presentation",
        ".md": "text/markdown",
        ".markdown": "text/markdown",
        ".csv": "text/csv",
        ".txt": "text/plain",
    }.get(ext, "application/octet-stream")

    etag = '"' + hashlib.sha256(data).hexdigest()[:32] + '"'
    return StreamingResponse(
        iter([data]),
        media_type=content_type,
        headers={
            "Content-Disposition": (
                f'inline; filename="{_safe_content_filename(filename)}"'
            ),
            "X-Content-Type-Options": "nosniff",
            "ETag": etag,
            "Cache-Control": "private, max-age=0, must-revalidate",
        },
    )


@router.post("/connections/{connection_id:int}/documents")
async def add_document_to_connection(
    connection_id: int,
    file: UploadFile = File(...),
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Add another PDF/DOCX/XLSX to an existing document connection."""
    from document_intelligence import ingest as doc_ingest
    from services.s3_storage import upload_company_document_to_s3_with_key

    connection = await _require_accessible_document_connection(
        db,
        connection_id=connection_id,
        current_user=current_user,
        require_write=True,
    )
    company_code = str(getattr(connection, "company_code", None) or current_user.company_id or "")
    if not company_code:
        raise HTTPException(status_code=400, detail="User company_id is required for document ingest.")
    try:
        doc_ingest._validate_upload(file)
        _url, key = await upload_company_document_to_s3_with_key(company_code, "doc_intel", file)
        result = await doc_ingest.enqueue_ingest_for_connection(
            db,
            connection=connection,
            company_code=company_code,
            user_id=current_user.id,
            file_locator=key,
            filename=file.filename,
        )
        return {"connection_id": connection.id, "filename": file.filename, **result}
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


def _detach_document_jobs(jobs: list) -> list:
    """Copy ORM job rows into thread-safe namespaces before asyncio.to_thread."""
    detached = []
    for job in jobs:
        detached.append(
            SimpleNamespace(
                id=job.id,
                filename=job.filename,
                status=job.status,
                company_code=job.company_code,
                attempt=int(getattr(job, "attempt", 0) or 0),
                timing_json=getattr(job, "timing_json", None),
            )
        )
    return detached


def _build_document_answer_payload(
    *,
    query: str,
    body: DocumentConnectionAnswerRequest,
    completed_jobs: list,
    session_messages: list[dict],
    connection_id: int,
    progress_hook: Optional[Callable[[str], None]] = None,
) -> dict[str, Any]:
    from document_intelligence import ingest as doc_ingest
    from document_intelligence import query_service
    from document_intelligence.query_understanding import understand_query

    doc_names = [j.filename for j in completed_jobs if j.filename]
    understanding = understand_query(
        query,
        documents=doc_names,
        session_messages=session_messages,
    )
    answer_meta_extra = {
        "intent": understanding.intent,
        **understanding.meta,
    }
    if understanding.retrieval_query and understanding.retrieval_query != query:
        answer_meta_extra["rewritten_query"] = understanding.retrieval_query
    if progress_hook:
        rewritten = understanding.retrieval_query or query
        progress_hook(f'Interpreted the question as: "{rewritten}"')

    if understanding.intent == "greeting":
        greeting_text = understanding.greeting_reply
        payload = {
            "job_id": completed_jobs[0].id if len(completed_jobs) == 1 else None,
            "filename": (
                completed_jobs[0].filename
                if len(completed_jobs) == 1
                else ", ".join(j.filename for j in completed_jobs)
            ),
            "ingest_status": doc_ingest.STATUS_COMPLETED,
            "query": query,
            "answer": greeting_text,
            "content": greeting_text,
            "response_type": "answer",
            "citations": [],
            "table_cell_citations": [],
            "chunk_ids": [],
            "requested_mode": body.mode,
            "effective_mode": body.mode,
            "generator": "greeting",
            "top_k": body.top_k,
            "min_score": body.min_score,
            "top_score": None,
            "abstained": False,
            "citation_policy": None,
            "hits": [],
            "answered_at": None,
            "answer_meta": answer_meta_extra,
            "figures": [],
        }
    else:
        try:
            if len(completed_jobs) == 1:
                payload = query_service.answer_for_job(
                    completed_jobs[0],
                    query,
                    top_k=body.top_k,
                    mode=body.mode,
                    min_score=body.min_score,
                    generator=body.generator,
                    detail_level=body.detail_level,
                    retrieval_query=understanding.retrieval_query or query,
                    fallback_retrieval_query=understanding.fallback_retrieval_query,
                    answer_meta_extra=answer_meta_extra,
                    prior_answer=body.prior_answer,
                    prior_chunk_ids=body.prior_chunk_ids,
                    progress_hook=progress_hook,
                )
            else:
                payload = query_service.answer_for_jobs(
                    completed_jobs,
                    query,
                    top_k=body.top_k,
                    mode=body.mode,
                    min_score=body.min_score,
                    generator=body.generator,
                    detail_level=body.detail_level,
                    retrieval_query=understanding.retrieval_query or query,
                    fallback_retrieval_query=understanding.fallback_retrieval_query,
                    answer_meta_extra=answer_meta_extra,
                    prior_answer=body.prior_answer,
                    prior_chunk_ids=body.prior_chunk_ids,
                    progress_hook=progress_hook,
                )
                payload["job_id"] = None
                payload["filename"] = ", ".join(j.filename for j in completed_jobs)
                payload["ingest_status"] = doc_ingest.STATUS_COMPLETED
        except query_service.JobIndexMissingError as exc:
            raise HTTPException(
                status_code=409,
                detail="Ingest index artifacts are missing. Retry ingest before answering.",
            ) from exc
        except query_service.JobNotReadyError as exc:
            raise HTTPException(
                status_code=409,
                detail=f"Document ingest is not completed (status={exc.status}).",
            ) from exc
        except Exception as exc:
            from document_intelligence.multi_query import JobsNotReadyError

            if isinstance(exc, JobsNotReadyError):
                raise HTTPException(
                    status_code=409,
                    detail="Ingest index artifacts are missing. Retry ingest before answering.",
                ) from exc
            if isinstance(exc, ValueError):
                raise HTTPException(status_code=400, detail=str(exc)) from exc
            raise

    payload["connection_id"] = connection_id
    payload["job_ids"] = [j.id for j in completed_jobs]
    payload["documents"] = [
        {"job_id": j.id, "filename": j.filename, "ingest_status": j.status}
        for j in completed_jobs
    ]
    return payload


async def _load_document_answer_context(
    connection_id: int,
    body: DocumentConnectionAnswerRequest,
    db: AsyncSession,
    current_user: User,
):
    from document_intelligence import ingest as doc_ingest

    connection = await _require_accessible_document_connection(
        db, connection_id=connection_id, current_user=current_user
    )
    company_code = str(getattr(connection, "company_code", None) or current_user.company_id or "")
    if not company_code:
        raise HTTPException(status_code=400, detail="User company_id is required for document answers.")

    query = (body.query or "").strip()
    if not query:
        raise HTTPException(status_code=400, detail="query cannot be empty")

    session_messages: list[dict] = []
    chat_session = None
    if body.session_id:
        from nlsql.agent_core.memory import ensure_session, load_chat_history

        chat_session = await ensure_session(
            user_id=current_user.id,
            company_code=company_code,
            connection=connection,
            session_id=body.session_id,
            db=db,
        )
        session_messages = await load_chat_history(chat_session.id, db)

    sidecar = await doc_ingest.get_document_connection_row(db, connection.id)
    job = None
    job_id = sidecar.ingest_job_id if sidecar else None
    if job_id:
        job = await doc_ingest.get_job_for_company(db, str(job_id), company_code)
    if job is None:
        job = await doc_ingest.get_job_for_connection(db, connection.id, company_code)
    ingest_status = (
        (job.status if job is not None else None)
        or (sidecar.ingest_status if sidecar else None)
        or ""
    )
    jobs = await doc_ingest.get_jobs_for_connection(db, connection.id, company_code)
    completed_jobs = [j for j in jobs if j.status == doc_ingest.STATUS_COMPLETED]
    if not completed_jobs:
        raise HTTPException(
            status_code=400,
            detail=(
                "Document ingest is not completed. "
                f"Current status={ingest_status or 'unknown'}. "
                "Poll GET /connections/{id}/ingest-status until status=completed."
            ),
        )
    return connection, company_code, query, completed_jobs, session_messages, chat_session


async def _persist_document_answer_turns(
    *,
    body: DocumentConnectionAnswerRequest,
    query: str,
    payload: dict[str, Any],
    chat_session,
    connection,
    db: AsyncSession,
    company_code: str,
    current_user: User,
) -> tuple[Optional[int], Optional[int]]:
    if not body.session_id:
        return None, None

    from nlsql.agent_core.memory import (
        find_latest_assistant_for_prompt,
        persist_assistant_turn,
        persist_user_turn,
        update_assistant_turn,
    )

    if chat_session is None:
        from nlsql.agent_core.memory import ensure_session

        chat_session = await ensure_session(
            user_id=current_user.id,
            company_code=company_code,
            connection=connection,
            session_id=body.session_id,
            db=db,
        )

    is_elaborate = (
        body.detail_level == "elaborate"
        and bool((body.prior_answer or "").strip())
    )
    persisted_session_id = chat_session.id
    assistant_message_id = None
    try:
        content = (payload.get("content") or payload.get("answer") or "").strip()
        # The structured citations and the table-cell pins. Persisting them
        # is what lets a reloaded chat show the real passage and the real
        # page, instead of a label parsed out of the Sources list.
        citation_details = payload.get("citation_details") or []
        cell_citations = payload.get("table_cell_citations") or []
        # The next questions the reader could ask. Persisted so a reloaded
        # chat keeps the chips -- the client reads them back out of
        # `thought_process.follow_ups`.
        follow_ups = payload.get("follow_ups") or []
        if is_elaborate:
            replace_id = body.replace_assistant_message_id
            if not replace_id:
                replace_id = await find_latest_assistant_for_prompt(
                    chat_session.id,
                    query,
                    db,
                )
            doc_meta = {
                "document_detail_level": "elaborate",
                "document_elaborated": True,
            }
            if follow_ups:
                doc_meta["follow_ups"] = follow_ups
            if replace_id:
                assistant_message_id = await update_assistant_turn(
                    int(replace_id),
                    content,
                    db,
                    prompt=query,
                    document_meta=doc_meta,
                    citations=citation_details,
                    table_cell_citations=cell_citations,
                )
            else:
                assistant_message_id = await persist_assistant_turn(
                    chat_session.id,
                    content,
                    None,
                    None,
                    db,
                    prompt=query,
                    turn_artifact=doc_meta,
                    citations=citation_details,
                    table_cell_citations=cell_citations,
                )
        else:
            await persist_user_turn(chat_session, query, connection.id, db)
            doc_meta = {}
            if follow_ups:
                doc_meta["follow_ups"] = follow_ups
            assistant_message_id = await persist_assistant_turn(
                chat_session.id,
                content,
                None,
                None,
                db,
                prompt=query,
                turn_artifact=doc_meta or None,
                citations=citation_details,
                table_cell_citations=cell_citations,
            )
    except HTTPException:
        raise
    except Exception as exc:
        logger.warning(
            "document answer persist failed connection_id=%s session_id=%s: %s",
            connection.id,
            chat_session.id,
            exc,
        )
    return persisted_session_id, assistant_message_id


@router.post(
    "/connections/{connection_id:int}/answer",
    response_model=DocumentConnectionAnswerResponse,
)
async def answer_document_connection(
    connection_id: int,
    body: DocumentConnectionAnswerRequest,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    from document_intelligence.observability import log_decision

    connection, company_code, query, completed_jobs, session_messages, chat_session = (
        await _load_document_answer_context(connection_id, body, db, current_user)
    )
    log_decision(
        "answer_request",
        transport="json",
        connection_id=connection.id,
        query=query[:96],
        doc_count=len(completed_jobs),
    )
    payload = _build_document_answer_payload(
        query=query,
        body=body,
        completed_jobs=completed_jobs,
        session_messages=session_messages,
        connection_id=connection.id,
    )
    persisted_session_id, assistant_message_id = await _persist_document_answer_turns(
        body=body,
        query=query,
        payload=payload,
        chat_session=chat_session,
        connection=connection,
        db=db,
        company_code=company_code,
        current_user=current_user,
    )
    payload["session_id"] = persisted_session_id
    if assistant_message_id is not None:
        payload["assistant_message_id"] = assistant_message_id
    return DocumentConnectionAnswerResponse(**payload)


@router.post("/connections/{connection_id:int}/answer/stream")
async def stream_document_connection_answer(
    connection_id: int,
    body: DocumentConnectionAnswerRequest,
    current_user: User = Depends(get_current_user),
):
    from config.database import db_manager
    from document_intelligence.answer_stream import (
        complete_event,
        final_answer_event,
        iter_typewriter,
        iter_with_heartbeat,
        reasoning_token_event,
        thinking_event,
    )

    if db_manager.SessionLocal is None:
        await db_manager.initialize_connection()

    async with db_manager.SessionLocal() as setup_db:
        connection, company_code, query, completed_jobs, session_messages, _chat_session = (
            await _load_document_answer_context(connection_id, body, setup_db, current_user)
        )
        detached_jobs = _detach_document_jobs(completed_jobs)
        connection_pk = connection.id

    async def event_source():
        from document_intelligence.observability import log_decision

        try:
            log_decision(
                "answer_request",
                transport="stream",
                connection_id=connection_pk,
                query=query[:96],
                doc_count=len(detached_jobs),
            )
            yield thinking_event(
                "understand",
                "Understanding the question",
                phase="analysis",
            )
            yield thinking_event(
                "retrieve",
                "Searching the document",
                phase="investigation",
            )
            # Collect detailed reasoning milestones emitted by the answer pipeline
            # (searching / re-ranking / selecting evidence) so the frontend can
            # surface them as narration instead of only generic milestones.
            progress_msgs: list[str] = []

            def progress_hook(msg: str) -> None:
                try:
                    progress_msgs.append(str(msg))
                except Exception:
                    pass

            payload = await asyncio.to_thread(
                _build_document_answer_payload,
                query=query,
                body=body,
                completed_jobs=detached_jobs,
                session_messages=session_messages,
                connection_id=connection_pk,
                progress_hook=progress_hook,
            )
            # Announce the compose step before its narration tokens so the
            # frontend has a step for the detailed reasoning to land on.
            yield thinking_event(
                "compose",
                "Writing the answer",
                phase="synthesis",
            )
            # Surface the detailed reasoning milestones as reasoning_token SSE
            # events so the thinking box shows real step-by-step detail.
            for msg in progress_msgs:
                yield reasoning_token_event(msg, node="compose")
            async with db_manager.SessionLocal() as persist_db:
                persist_connection = (
                    await persist_db.execute(
                        select(Connection).where(Connection.id == connection_pk)
                    )
                ).scalar_one()
                persisted_session_id, assistant_message_id = await _persist_document_answer_turns(
                    body=body,
                    query=query,
                    payload=payload,
                    chat_session=None,
                    connection=persist_connection,
                    db=persist_db,
                    company_code=company_code,
                    current_user=current_user,
                )
            payload["session_id"] = persisted_session_id
            if assistant_message_id is not None:
                payload["assistant_message_id"] = assistant_message_id
            content = (payload.get("content") or payload.get("answer") or "").strip()
            async for token in iter_typewriter(content):
                yield token
            response = DocumentConnectionAnswerResponse(**payload)
            yield final_answer_event(response.model_dump())
            yield complete_event()
        except HTTPException as exc:
            detail = exc.detail if isinstance(exc.detail, str) else str(exc.detail)
            yield final_answer_event({"error": detail, "response_type": "error"})
            yield complete_event()
        except Exception as exc:
            logger.warning(
                "document answer stream failed connection_id=%s: %s",
                connection_pk,
                exc,
            )
            yield final_answer_event({"error": str(exc), "response_type": "error"})
            yield complete_event()

    return StreamingResponse(
        iter_with_heartbeat(event_source()),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )


@router.post("/test-connection")
async def test_connection(
    request: Request,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user)
):
    '''Tests a database connection by temporarily establishing a pool and fetching tables.'''
    connection, schema_file, proxy_user = await _parse_connection_request(
        request,
        current_user=current_user,
    )
    if str(connection.type or "").lower() == DOCUMENT_CONNECTION_TYPE:
        return {
            "success": True,
            "message": "Document connection accepted. Ingest starts after create.",
            "supported": False,
        }
    temp_conn_id = -1
    
    try:
        if proxy_user:
            if schema_file is None:
                raise HTTPException(status_code=400, detail="schema_file is required for Tres users.")
            schema_sql = await _read_uploaded_schema_text(schema_file)
            try:
                resolved_database, parsed_tables = parse_mysql_schema_dump(
                    schema_sql,
                    database_name=connection.database,
                )
            except ValueError as exc:
                raise HTTPException(status_code=400, detail=str(exc)) from exc

            tables_list = [
                {
                    "name": entry.get("table_name"),
                    "schema": entry.get("schema_name"),
                    "tableComment": entry.get("table_comment"),
                }
                for entry in parsed_tables
            ]
            probe_target = SimpleNamespace(
                id=temp_conn_id,
                type="mysql",
                host=connection.host,
                port=infer_proxy_port_from_url(connection.host),
                database=resolved_database,
                username=connection.username,
                encrypted_password=encrypt_password(connection.password),
            )
            probe_ok, _probe_error = await probe_connection_for_refresh(probe_target)
            print(
                f"[TRES_PROXY] test-connection schema+probe "
                f"user_id={current_user.id} database={resolved_database} "
                f"tables={len(tables_list)} probe_ok={probe_ok}"
            )
            if not probe_ok:
                raise HTTPException(
                    status_code=400,
                    detail="Proxy unavailable. Please check proxy credentials and retry.",
                )
            return {
                "success": True,
                "message": "Connection successful!",
                "database_type": "mysql",
                "database": resolved_database,
                "tables": tables_list,
                "total_tables": len(tables_list)
            }

        connection_details = {
            "type": connection.type,
            "host": connection.host,
            "port": int(connection.port),
            "database": connection.database,
            "username": connection.username,
            "encrypted_password": encrypt_password(connection.password),
            "schema_name": connection.schemaName,
            "ssl_mode": connection.ssl_mode or "prefer",
            "is_read_only": connection.is_read_only,
            "statement_timeout_ms": connection.statement_timeout_ms,
        }
        
        success = await connection_pool.establish_connection(
            temp_conn_id,
            connection_details
        )
        
        if not success:
            detail = "Connection failed. Please check your credentials and connection parameters."
            if str(connection.type or "").lower() == "mongodb":
                detail += (
                    " If the API runs in Docker, use host host.docker.internal "
                    "(not 127.0.0.1) and ensure Mongo is running on the mapped port (e.g. 27018)."
                )
            raise HTTPException(status_code=400, detail=detail)

        # Test connection by fetching tables
        def test_connection_sync():
            pool_info = connection_pool.pools[temp_conn_id]
            db_type = connection.type.lower()
            if db_type == "mongodb":
                return get_mongodb_collections(pool_info["pool"], connection.database)
            with pool_info["pool"].connect() as pool_conn:
                if db_type == 'mysql':
                    # Validate database exists
                    exists = pool_conn.execute(
                        text("SELECT COUNT(*) FROM information_schema.SCHEMATA WHERE SCHEMA_NAME = :db_name"),
                        {"db_name": connection.database}
                    ).scalar()
                    if not exists:
                        raise ValueError(f"Database '{connection.database}' does not exist on this server.")
                    # For MySQL, schema = database — also validate schemaName if provided separately
                    schema_input = connection.schemaName
                    if schema_input and schema_input != connection.database:
                        exists = pool_conn.execute(
                            text("SELECT COUNT(*) FROM information_schema.SCHEMATA WHERE SCHEMA_NAME = :db_name"),
                            {"db_name": schema_input}
                        ).scalar()
                        if not exists:
                            raise ValueError(f"Schema '{schema_input}' does not exist on this server.")
                    return get_mysql_tables(pool_conn, connection.database)
                elif db_type == 'postgresql':
                    schema_input = connection.schemaName
                    if schema_input:
                        exists = pool_conn.execute(
                            text("SELECT COUNT(*) FROM information_schema.schemata WHERE schema_name = :schema"),
                            {"schema": schema_input}
                        ).scalar()
                        if not exists:
                            raise ValueError(f"Schema '{schema_input}' does not exist in this database.")
                    return get_postgres_tables(pool_conn, schema_input)
            return []

        tables_list = await asyncio.to_thread(test_connection_sync)

        return {
            "success": True,
            "message": "Connection successful!",
            "database_type": connection.type,
            "tables": tables_list,
            "total_tables": len(tables_list)
        }

    except MavenDBAccessRestrictedError:
        raise
    except HTTPException:
        raise
    except ValueError as e:
        raise HTTPException(status_code=400, detail=sanitize_error_message(e, max_len=255))
    except Exception as e:
        raise HTTPException(
            status_code=500,
            detail=f"Connection test failed: {sanitize_error_message(e, max_len=255)}",
        )
    finally:
        await connection_pool.close_connection(temp_conn_id)

@router.get("/connections/{connection_id:int}/tables")
async def get_tables_by_connection_id(
    connection_id: int,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user)
):
    # Get connection from database (async)
    stmt = select(Connection).where(Connection.id == connection_id)
    result = await db.execute(stmt)
    connection = result.scalar_one_or_none()
    
    if not connection:
        raise HTTPException(status_code=404, detail="Connection not found")

    permission = await calculate_connection_permission(current_user, connection, db)
    if not permission:
        raise HTTPException(status_code=403, detail="Access denied")

    _raise_if_document_sql_unsupported(connection)
    
    try:
        if is_remote_query_proxy_connection(connection):
            metadata_bundle = await ensure_connection_table_metadata(
                db,
                user=current_user,
                connection=connection,
            )
            tables_list = [
                {
                    "name": entry.get("table_name"),
                    "schema": entry.get("schema_name"),
                    "tableComment": entry.get("table_comment"),
                }
                for entry in metadata_bundle.get("tables", [])
            ]
            print(
                f"[TRES_PROXY] served table listing from cached metadata "
                f"connection_id={connection.id} user_id={current_user.id} "
                f"tables={len(tables_list)} status={metadata_bundle.get('metadata_status')}"
            )
            return {
                "success": True,
                "message": "Tables fetched successfully!",
                "database_type": connection.type,
                "tables": tables_list,
                "total_tables": len(tables_list)
            }

        # Establish connection pool if needed 
        if connection_id not in connection_pool.pools:
            connection_details = {
                "type": connection.type,
                "host": connection.host,
                "port": connection.port,
                "database": connection.database,
                "username": connection.username,
                "encrypted_password": connection.encrypted_password
            }
            
            established = await connection_pool.establish_connection(
                connection_id,
                connection_details
            )
            
            if not established:
                raise HTTPException(status_code=503, detail="Failed to establish database connection pool.")
        
        # Get tables from connection pool
        def get_tables_sync():
            pool_info = connection_pool.pools[connection_id]
            db_type = connection.type.lower()
            if db_type == "mongodb":
                return get_mongodb_collections(pool_info["pool"], connection.database)
            with pool_info["pool"].connect() as pool_conn:
                if db_type == 'postgresql':
                    # Use schema_name from connection if available (e.g., for Shopify)
                    schema_name = connection.schema_name if hasattr(connection, 'schema_name') else None
                    return get_postgres_tables(pool_conn, schema_name)
                elif db_type == 'mysql':
                    return get_mysql_tables(pool_conn, connection.database)
            return []
        
        tables_list = await asyncio.to_thread(get_tables_sync)
        
        return {
            "success": True,
            "message": "Tables fetched successfully!",
            "database_type": connection.type,
            "tables": tables_list,
            "total_tables": len(tables_list)
        }
        
    except MavenDBAccessRestrictedError:
        raise
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error fetching tables for connection {connection_id}: {e}")
        raise HTTPException(status_code=500, detail="Failed to fetch tables.")


@router.get(
    "/connections/table-context",
    response_model=ConnectionTableContextResponse,
)
@router.get(
    "/connections/{connection_id:int}/table-context",
    response_model=ConnectionTableContextResponse,
)
async def get_connection_table_context(
    connection_id: Optional[int] = None,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
    force_refresh: bool = Query(False, description="Force live metadata extraction instead of using cached data."),
    search: Optional[str] = Query(None, description="Case-insensitive substring search on table_name."),
    page: Optional[int] = Query(None, ge=1, description="1-based page number for paginated infinite scroll."),
    page_size: int = Query(20, ge=1, le=200, description="Number of rows to return per page when page is provided."),
):
    connection = await _resolve_connection_for_request(
        db=db,
        current_user=current_user,
        connection_id=connection_id,
    )
    effective_connection_id = connection.id

    if force_refresh:
        refresh_result = await refresh_connection_table_metadata_from_source(
            db,
            user=current_user,
            connection=connection,
        )
        metadata_bundle = {
            "tables": refresh_result["tables"],
            "metadata_status": refresh_result["metadata_status"],
            "cache_status": refresh_result["cache_status"],
        }
        recommendations = refresh_result["recommendations"]
        recommendation_status = refresh_result["recommendation_status"]
        debug_logs = refresh_result.get("debug_logs", [])
    else:
        metadata_bundle = await ensure_connection_table_metadata(
            db,
            user=current_user,
            connection=connection,
            force_refresh=False,
        )

        recommendation_status = "ready"
        debug_logs = []
        recommendations = await get_connection_table_preferences(
            db,
            user_id=current_user.id,
            connection_id=effective_connection_id,
        )
        if not recommendations:
            recommendations, debug_logs = await refresh_connection_table_preferences(
                db,
                user=current_user,
                connection=connection,
                company_code=getattr(current_user, "company_id", None),
            )
            recommendation_status = "generated"

    filtered_tables = _filter_by_table_name(metadata_bundle["tables"], search)
    filtered_recommendations = _filter_by_table_name(recommendations, search)
    pinned_recommendations, paged_tables, total_table_count, recommended_count, has_more = _split_table_context_payload(
        tables=filtered_tables,
        recommendations=filtered_recommendations,
        page=page,
        page_size=page_size,
    )

    # Combine pinned recommendations with paged tables
    combined_tables = pinned_recommendations + paged_tables

    return _build_connection_table_context_response(
        connection_id=effective_connection_id,
        user_id=current_user.id,
        recommendation_status=recommendation_status,
        search=_normalize_optional_text(search),
        page=page,
        page_size=page_size if page is not None else None,
        total_table_count=total_table_count,
        has_more=has_more,
        tables=combined_tables,
        debug=debug_logs,
    )


@router.get("/connections/{connection_id:int}/table-context/stream")
@router.get("/connections/table-context/stream")
async def stream_connection_table_context(
    connection_id: Optional[int] = None,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
    force_refresh: bool = Query(False, description="Force live metadata extraction instead of using cached data."),
):
    connection = await _resolve_connection_for_request(
        db=db,
        current_user=current_user,
        connection_id=connection_id,
    )
    effective_connection_id = connection.id

    async def event_generator():
        yield f"data: {json.dumps({'type': 'start', 'connection_id': effective_connection_id, 'force_refresh': force_refresh})}\n\n"

        if force_refresh:
            refresh_result = await refresh_connection_table_metadata_from_source(
                db,
                user=current_user,
                connection=connection,
            )
            metadata_bundle = {
                "tables": refresh_result["tables"],
                "metadata_status": refresh_result["metadata_status"],
                "cache_status": refresh_result["cache_status"],
            }
            recommendations = refresh_result["recommendations"]
            recommendation_status = refresh_result["recommendation_status"]
        else:
            metadata_bundle = await ensure_connection_table_metadata(
                db,
                user=current_user,
                connection=connection,
                force_refresh=False,
            )
            recommendations = await get_connection_table_preferences(
                db,
                user_id=current_user.id,
                connection_id=effective_connection_id,
            )
            recommendation_status = "ready"
            if not recommendations:
                recommendations, _ = await refresh_connection_table_preferences(
                    db,
                    user=current_user,
                    connection=connection,
                    company_code=getattr(current_user, "company_id", None),
                )
                recommendation_status = "generated"

        yield f"data: {json.dumps({'type': 'metadata_ready', 'metadata_status': metadata_bundle['metadata_status'], 'cache_status': metadata_bundle['cache_status'], 'table_count': len(metadata_bundle['tables'])})}\n\n"

        pinned_recommendations, remaining_tables, total_table_count, recommended_count, has_more = _split_table_context_payload(
            tables=metadata_bundle["tables"],
            recommendations=recommendations,
            page=None,
            page_size=len(metadata_bundle["tables"]) or 1,
        )

        if force_refresh:
            yield f"data: {json.dumps({'type': 'recommendations_ready', 'recommendation_status': recommendation_status, 'recommendation_count': recommended_count})}\n\n"
        else:
            if recommendation_status != "ready":
                yield f"data: {json.dumps({'type': 'recommendations_generating'})}\n\n"
            yield f"data: {json.dumps({'type': 'recommendations_ready', 'recommendation_status': recommendation_status, 'recommendation_count': recommended_count})}\n\n"

        final_payload = _build_connection_table_context_response(
            connection_id=effective_connection_id,
            user_id=current_user.id,
            recommendation_status=recommendation_status,
            search=None,
            page=None,
            page_size=None,
            total_table_count=total_table_count,
            has_more=has_more,
            tables=pinned_recommendations,
        )
        yield f"data: {json.dumps({'type': 'complete', 'payload': final_payload.model_dump(mode='json')}, default=str)}\n\n"

    return StreamingResponse(
        event_generator(),
        media_type="text/event-stream",
        headers={
            "X-Accel-Buffering": "no",
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
        },
    )


@router.post(
    "/connections/schema/refresh",
    response_model=ConnectionSchemaRefreshDispatchResponse,
    status_code=status.HTTP_202_ACCEPTED,
)
@router.post(
    "/connections/{connection_id:int}/schema/refresh",
    response_model=ConnectionSchemaRefreshDispatchResponse,
    status_code=status.HTTP_202_ACCEPTED,
)
async def refresh_connection_schema(
    connection_id: Optional[int] = None,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    connection = await _resolve_connection_for_request(
        db=db,
        current_user=current_user,
        connection_id=connection_id,
    )
    _raise_if_document_sql_unsupported(connection)

    dispatch = await dispatch_connection_schema_refresh(
        connection_id=connection.id,
        connection_user_id=connection.user_id,
        requested_by_user_id=current_user.id,
    )
    request_id = dispatch.get("request_id")
    if not request_id:
        raise HTTPException(status_code=403, detail=dispatch)
    return ConnectionSchemaRefreshDispatchResponse(
        request_id=request_id,
        connection_id=connection.id,
        status="queued" if dispatch.get("status") == "enqueued" else dispatch.get("status", "queued"),
        progress_percent=int(dispatch.get("progress_percent") or 0),
        message=dispatch.get("message") or "Schema refresh is queued.",
        status_url=f"/connections/{connection.id}/schema/refresh/{request_id}",
    )


@router.get(
    "/connections/{connection_id:int}/schema/refresh/{request_id}",
    response_model=ConnectionSchemaRefreshStatusResponse,
)
async def get_connection_schema_refresh_status(
    connection_id: int,
    request_id: str,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    connection = await _resolve_connection_for_request(
        db=db,
        current_user=current_user,
        connection_id=connection_id,
    )
    payload = await get_schema_refresh_job(request_id)
    if payload is None or int(payload.get("connection_id") or 0) != connection.id:
        raise HTTPException(status_code=404, detail="Schema refresh request not found.")
    return ConnectionSchemaRefreshStatusResponse(**payload)


@router.get(
    "/connections/{connection_id:int}/files/parse-status",
    response_model=FileParseStatusResponse,
)
async def get_file_parse_status(
    connection_id: int,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    connection = await _resolve_connection_for_request(
        db=db,
        current_user=current_user,
        connection_id=connection_id,
    )
    _require_file_source_connection(connection)
    return FileParseStatusResponse(
        **await spreadsheet_inspection_service.get_parse_status(
            db,
            connection_id=connection.id,
        )
    )


@router.get(
    "/connections/{connection_id:int}/files/sheets",
    response_model=FileSheetSnapshotListResponse,
)
async def get_file_sheet_snapshots(
    connection_id: int,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    connection = await _resolve_connection_for_request(
        db=db,
        current_user=current_user,
        connection_id=connection_id,
    )
    _require_file_source_connection(connection)
    return FileSheetSnapshotListResponse(
        **await spreadsheet_inspection_service.list_sheets(
            db,
            connection_id=connection.id,
        )
    )


@router.get(
    "/connections/{connection_id:int}/files/tables",
    response_model=FileDetectedTableListResponse,
)
async def get_file_detected_tables(
    connection_id: int,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    connection = await _resolve_connection_for_request(
        db=db,
        current_user=current_user,
        connection_id=connection_id,
    )
    _require_file_source_connection(connection)
    return FileDetectedTableListResponse(
        **await spreadsheet_inspection_service.list_tables(
            db,
            connection_id=connection.id,
        )
    )


@router.get(
    "/connections/{connection_id:int}/files/warnings",
    response_model=FileParseWarningListResponse,
)
async def get_file_parse_warnings(
    connection_id: int,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    connection = await _resolve_connection_for_request(
        db=db,
        current_user=current_user,
        connection_id=connection_id,
    )
    _require_file_source_connection(connection)
    return FileParseWarningListResponse(
        **await spreadsheet_inspection_service.list_warnings(
            db,
            connection_id=connection.id,
        )
    )


@router.post(
    "/connections/{connection_id:int}/files/parse",
    response_model=FileParseStatusResponse,
)
@router.post(
    "/connections/{connection_id:int}/files/refresh",
    response_model=FileParseStatusResponse,
)
async def trigger_file_parse_refresh(
    connection_id: int,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    connection = await _resolve_connection_for_request(
        db=db,
        current_user=current_user,
        connection_id=connection_id,
    )
    _require_file_source_connection(connection)

    try:
        await spreadsheet_refresh_coordinator.refresh_connection_schema(
            db,
            connection=connection,
            user=current_user,
            force_refresh=True,
        )
    except Exception as exc:
        logger.exception(
            "File parse/refresh failed for connection_id=%s user_id=%s",
            connection.id,
            current_user.id,
        )
        raise HTTPException(
            status_code=502,
            detail="File parse or refresh failed. Please verify the source file and retry.",
        ) from exc

    return FileParseStatusResponse(
        **await spreadsheet_inspection_service.get_parse_status(
            db,
            connection_id=connection.id,
        )
    )


@router.post(
    "/connections/{connection_id:int}/files/query",
    response_model=FileQueryResponse,
)
async def run_file_safe_query(
    connection_id: int,
    request_body: FileQueryRequest,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    connection = await _resolve_connection_for_request(
        db=db,
        current_user=current_user,
        connection_id=connection_id,
    )
    _require_file_source_connection(connection)

    try:
        execution_result = await spreadsheet_ingestion_orchestrator.execute_query(
            db,
            connection=connection,
            user=current_user,
            query=request_body.query,
        )
    except Exception as exc:
        logger.exception(
            "Safe file query failed for connection_id=%s user_id=%s",
            connection.id,
            current_user.id,
        )
        raise HTTPException(
            status_code=400,
            detail=str(exc),
        ) from exc

    return FileQueryResponse(
        connection_id=connection.id,
        columns=execution_result.columns,
        rows=execution_result.rows,
        row_count=execution_result.row_count,
        truncated=execution_result.truncated,
        duration_ms=execution_result.duration_ms,
        normalized_query=execution_result.normalized_query,
        table_names=execution_result.table_names,
    )


@router.get(
    "/connections/table-recommendations",
    response_model=ConnectionTableRecommendationListResponse,
)
@router.get(
    "/connections/{connection_id:int}/table-recommendations",
    response_model=ConnectionTableRecommendationListResponse,
)
async def get_connection_table_recommendations(
    connection_id: Optional[int] = None,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
    search: Optional[str] = Query(None, description="Case-insensitive substring search on table_name."),
    page: Optional[int] = Query(None, ge=1, description="1-based page number for paginated infinite scroll."),
    page_size: int = Query(20, ge=1, le=200, description="Number of rows to return per page when page is provided."),
):
    connection = await _resolve_connection_for_request(
        db=db,
        current_user=current_user,
        connection_id=connection_id,
    )
    effective_connection_id = connection.id

    recommendations = await get_connection_table_preferences(
        db,
        user_id=current_user.id,
        connection_id=effective_connection_id,
    )
    recommendation_status = "ready"
    if not recommendations:
        recommendations, _ = await refresh_connection_table_preferences(
            db,
            user=current_user,
            connection=connection,
            company_code=getattr(current_user, "company_id", None),
        )
        recommendation_status = "generated"

    recommendations.sort(key=lambda x: x.get("relevance_score") or 0, reverse=True)
    filtered_recommendations = _filter_by_table_name(recommendations, search)
    paged_recommendations, total_table_count, has_more = _paginate_items(
        filtered_recommendations,
        page=page,
        page_size=page_size,
    )

    return ConnectionTableRecommendationListResponse(
        connection_id=effective_connection_id,
        generated_for_user_id=current_user.id,
        recommendation_status=recommendation_status,
        search=_normalize_optional_text(search),
        page=page,
        page_size=page_size if page is not None else None,
        total_table_count=total_table_count,
        has_more=has_more,
        tables=_coerce_joins_in_recs(paged_recommendations),
    )


@router.post(
    "/connections/table-recommendations/refresh",
    response_model=ConnectionTableRecommendationListResponse,
)
@router.post(
    "/connections/{connection_id:int}/table-recommendations/refresh",
    response_model=ConnectionTableRecommendationListResponse,
)
async def refresh_connection_recommendations(
    connection_id: Optional[int] = None,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    connection = await _resolve_connection_for_request(
        db=db,
        current_user=current_user,
        connection_id=connection_id,
    )

    recommendations, _ = await refresh_connection_table_preferences(
        db,
        user=current_user,
        connection=connection,
        company_code=getattr(current_user, "company_id", None),
    )
    return ConnectionTableRecommendationListResponse(
        connection_id=connection.id,
        generated_for_user_id=current_user.id,
        recommendation_status="refreshed",
        total_table_count=len(recommendations),
        has_more=False,
        tables=_coerce_joins_in_recs(recommendations),
    )


@router.put(
    "/connections/table-recommendations/selection",
    response_model=ConnectionTableRecommendationListResponse,
)
@router.put(
    "/connections/{connection_id:int}/table-recommendations/selection",
    response_model=ConnectionTableRecommendationListResponse,
)
async def update_connection_table_selection(
    request: ConnectionTableSelectionUpdateRequest,
    connection_id: Optional[int] = None,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    connection = await _resolve_connection_for_request(
        db=db,
        current_user=current_user,
        connection_id=connection_id,
    )
    permission = await calculate_connection_permission(current_user, connection, db)
    if permission != "delete":
        raise HTTPException(
            status_code=403,
            detail="Only owners and admins can update selected tables for a connection.",
        )

    try:
        recommendations = await apply_connection_table_selection(
            db,
            user=current_user,
            connection=connection,
            selected_tables=request.selected_tables,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    return ConnectionTableRecommendationListResponse(
        connection_id=connection.id,
        generated_for_user_id=current_user.id,
        recommendation_status="updated",
        total_table_count=len(recommendations),
        has_more=False,
        tables=_coerce_joins_in_recs(recommendations),
    )


@router.patch(
    "/connections/{connection_id:int}/table-selection",
    response_model=TableSelectionSaveResponse,
)
async def save_connection_table_selection(
    connection_id: int,
    request: TableSelectionSaveRequest,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """
    Save the user's selected tables for a connection.

    Receives the complete list of selected table names. Sets is_selected=true
    for all tables in the list and is_selected=false for all others.
    Call GET /connections/{connection_id}/table-recommendations afterwards
    to fetch the full updated list.
    """
    connection = await _resolve_connection_for_request(
        db=db,
        current_user=current_user,
        connection_id=connection_id,
    )

    selected = await save_table_selection(
        db,
        user_id=current_user.id,
        connection_id=connection.id,
        selected_tables=request.selected_tables,
    )

    return TableSelectionSaveResponse(
        connection_id=connection.id,
        selected_tables=selected,
        total_selected=len(selected),
    )


def _pref_to_recommendation_response(pref: ConnectionTablePreference) -> ConnectionTableRecommendationResponse:
    try:
        columns = json.loads(pref.columns_json) if pref.columns_json else {}
    except (json.JSONDecodeError, TypeError):
        columns = {}
    try:
        matched_terms = json.loads(pref.matched_terms_json) if pref.matched_terms_json else []
    except (json.JSONDecodeError, TypeError):
        matched_terms = []
    joins_response = _build_join_list_response(pref.table_name, _parse_joins(pref))
    return ConnectionTableRecommendationResponse(
        table_name=pref.table_name,
        database_name=pref.database_name,
        schema_name=pref.schema_name,
        table_comment=pref.table_comment,
        table_desc=pref.table_desc,
        columns=columns,
        joins=JoinDirections(outgoing=joins_response.outgoing, incoming=joins_response.incoming),
        is_available=bool(pref.is_available),
        is_recommended=bool(pref.is_recommended),
        is_selected=bool(pref.is_selected),
        selection_source=pref.selection_source,
        relevance_score=pref.relevance_score,
        recommendation_reason=pref.recommendation_reason,
        matched_terms=matched_terms,
    )


@router.patch(
    "/connections/{connection_id}/table-preferences/{table_name}",
    response_model=ConnectionTableRecommendationResponse,
)
async def update_table_preference(
    connection_id: int,
    table_name: str,
    request: TablePreferenceUpdateRequest,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    await _resolve_connection_for_request(
        db=db,
        current_user=current_user,
        connection_id=connection_id,
    )

    result = await db.execute(
        select(ConnectionTablePreference).where(
            ConnectionTablePreference.user_id == current_user.id,
            ConnectionTablePreference.connection_id == connection_id,
            ConnectionTablePreference.table_name == table_name,
        )
    )
    pref = result.scalar_one_or_none()
    if pref is None:
        raise HTTPException(status_code=404, detail=f"Table preference not found: {table_name}")

    if request.table_desc is not None:
        pref.table_desc = request.table_desc
    if request.table_comment is not None:
        pref.table_comment = request.table_comment

    await db.commit()
    await db.refresh(pref)
    return _pref_to_recommendation_response(pref)


@router.patch(
    "/connections/{connection_id}/table-preferences/{table_name}/column/{column_name}",
    response_model=ConnectionTableRecommendationResponse,
)
async def update_column_preference(
    connection_id: int,
    table_name: str,
    column_name: str,
    request: ColumnUpdateRequest,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    await _resolve_connection_for_request(
        db=db,
        current_user=current_user,
        connection_id=connection_id,
    )

    result = await db.execute(
        select(ConnectionTablePreference).where(
            ConnectionTablePreference.user_id == current_user.id,
            ConnectionTablePreference.connection_id == connection_id,
            ConnectionTablePreference.table_name == table_name,
        )
    )
    pref = result.scalar_one_or_none()
    if pref is None:
        raise HTTPException(status_code=404, detail=f"Table preference not found: {table_name}")

    try:
        columns = json.loads(pref.columns_json) if pref.columns_json else {}
    except (json.JSONDecodeError, TypeError):
        columns = {}

    if column_name not in columns:
        raise HTTPException(status_code=404, detail=f"Column not found: {column_name}")

    col = columns[column_name]
    if not isinstance(col, dict):
        col = {"datatype": col, "description": ""}

    if request.datatype is not None:
        col["datatype"] = request.datatype
    if request.description is not None:
        col["description"] = request.description

    columns[column_name] = col
    pref.columns_json = json.dumps(columns)

    await db.commit()
    await db.refresh(pref)
    return _pref_to_recommendation_response(pref)


# ---------------------------------------------------------------------------
# Join management helpers
# ---------------------------------------------------------------------------

# Maps a raw datatype string to a broad family for compatibility checks.
_TYPE_FAMILIES: dict[str, str] = {}
for _t in ("int", "integer", "bigint", "smallint", "tinyint", "mediumint",
           "serial", "bigserial", "float", "double", "decimal", "numeric",
           "real", "money", "number"):
    _TYPE_FAMILIES[_t] = "numeric"
for _t in ("varchar", "char", "text", "nvarchar", "nchar", "ntext", "string",
           "character varying", "character"):
    _TYPE_FAMILIES[_t] = "string"
for _t in ("uuid", "uniqueidentifier"):
    _TYPE_FAMILIES[_t] = "uuid"
for _t in ("bool", "boolean"):
    _TYPE_FAMILIES[_t] = "boolean"
for _t in ("date", "datetime", "timestamp", "timestamptz", "time"):
    _TYPE_FAMILIES[_t] = "datetime"


def _type_family(raw: str) -> str:
    """Normalise a raw datatype string to a broad family name."""
    key = raw.lower().split("(")[0].strip()
    return _TYPE_FAMILIES.get(key, "other")


def _coerce_joins_in_recs(recs: list) -> list:
    """Convert joins from raw list [] to {outgoing, incoming} dict in table recommendation dicts."""
    result = []
    for r in recs:
        if isinstance(r, dict) and isinstance(r.get("joins"), list):
            table_name = r.get("table_name", "")
            outgoing, incoming = [], []
            for j in r["joins"]:
                if not isinstance(j, dict):
                    continue
                if j.get("left_table") == table_name:
                    outgoing.append(j)
                elif j.get("right_table") == table_name:
                    incoming.append(j)
                elif j.get("left_table") is None and j.get("target_table") is not None:
                    outgoing.append(j)
            r = {**r, "joins": {"outgoing": outgoing, "incoming": incoming}}
        result.append(r)
    return result


def _parse_join_sql(join_sql: str) -> dict:
    """Parse 'left_table.left_col = right_table.right_col' into components."""
    try:
        left_side, right_side = [s.strip() for s in join_sql.split("=", 1)]
        lt, lc = left_side.strip().rsplit(".", 1)
        rt, rc = right_side.strip().rsplit(".", 1)
        return {"left_table": lt, "left_column": lc, "right_table": rt, "right_column": rc}
    except Exception:
        return {}


def _normalize_join(j: dict) -> dict:
    """Ensure every join dict has a stable, content-hash join_id.

    For joins that already have all 4 identity fields (user-defined or previously
    fully populated), recompute join_id from MD5(left_table:left_column:right_table:right_column)
    so the ID matches what table_recommendation_service produces for the same join.

    For old pipeline-format joins that only have join_sql/join_desc/target_table,
    parse join_sql to extract the fields first, then apply the same formula.
    """
    lt = j.get("left_table", "")
    lc = j.get("left_column", "")
    rt = j.get("right_table", "")
    rc = j.get("right_column", "")

    if lt and lc and rt and rc:
        # All fields present — compute stable content-hash ID and return updated dict
        stable_id = hashlib.md5(f"{lt}:{lc}:{rt}:{rc}".encode()).hexdigest()
        return {**j, "join_id": stable_id}

    # Missing fields — try to parse from join_sql
    join_sql = j.get("join_sql", "")
    parsed = _parse_join_sql(join_sql) if join_sql else {}
    if not parsed:
        return j  # can't parse — return as-is
    stable_id = hashlib.md5(
        f"{parsed['left_table']}:{parsed['left_column']}:{parsed['right_table']}:{parsed['right_column']}".encode()
    ).hexdigest()
    return {
        "join_id":      stable_id,
        "left_table":   parsed["left_table"],
        "right_table":  parsed["right_table"],
        "left_column":  parsed["left_column"],
        "right_column": parsed["right_column"],
        "join_sql":     join_sql,
        "join_type":    j.get("join_type") or "INNER",
        "edge_type":    j.get("edge_type") or "INFERRED",
        "join_desc":    j.get("join_desc"),
        "source":       j.get("source") or "agent3",
        "target_table": j.get("target_table"),
    }


def _parse_joins(pref: ConnectionTablePreference) -> list[dict]:
    try:
        raw = json.loads(pref.joins_json) if pref.joins_json else []
    except (json.JSONDecodeError, TypeError):
        return []
    return [_normalize_join(j) for j in raw]


def _build_join_list_response(table_name: str, joins: list[dict]) -> JoinListResponse:
    outgoing: list[JoinEntry] = []
    incoming: list[JoinEntry] = []
    for j in joins:
        try:
            entry = JoinEntry(**j)
        except Exception:
            continue
        if entry.left_table == table_name:
            outgoing.append(entry)
        elif entry.right_table == table_name:
            incoming.append(entry)
        elif entry.left_table is None and entry.target_table is not None:
            # Fallback: couldn't parse join_sql — still show it as outgoing
            outgoing.append(entry)
    return JoinListResponse(table_name=table_name, outgoing=outgoing, incoming=incoming)


async def _check_join_compatibility(
    left_table: str,
    left_column: str,
    left_dtype: str,
    right_table: str,
    right_column: str,
    right_dtype: str,
    company_code: str,
    connection_id: int,
) -> tuple[bool, str]:
    """Return (is_compatible, warning_message). Compatible when types match OR Agent-3 KB has a record."""
    types_ok = _type_family(left_dtype) == _type_family(right_dtype)

    kb_ok = False
    try:
        from nlsql.agent_core.kb_adapter import KBAdapter
        kb_joins = await KBAdapter().get_joins(
            [left_table, right_table],
            company_code,
            connection_id,
        )
        kb_ok = any(
            j["left_column"] == left_column and j["right_column"] == right_column
            for j in kb_joins
        )
    except Exception:
        pass

    if types_ok or kb_ok:
        return True, ""

    msg = (
        f"No joining capability detected between "
        f"`{left_table}.{left_column}` ({left_dtype}) and "
        f"`{right_table}.{right_column}` ({right_dtype}). "
        f"By clicking Yes you confirm this join and it will be saved to the KB."
    )
    return False, msg


# ---------------------------------------------------------------------------
# GET — list joins (incoming / outgoing)
# ---------------------------------------------------------------------------

# ---------------------------------------------------------------------------
# POST — add join
# ---------------------------------------------------------------------------

@router.post(
    "/connections/{connection_id}/table-preferences/{left_table}/joins",
)
async def add_table_join(
    connection_id: int,
    left_table: str,
    request: JoinCreateRequest,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    print(f"\n[ADD JOIN] Starting add for connection_id={connection_id}, left_table={left_table}, right_table={request.right_table}")

    await _resolve_connection_for_request(db=db, current_user=current_user, connection_id=connection_id)
    company_code = getattr(current_user, "company_id", None) or ""
    print(f"[ADD JOIN] ✓ Connection resolved, company_code={company_code}")

    # Fetch both table preferences
    left_result = await db.execute(
        select(ConnectionTablePreference).where(
            ConnectionTablePreference.user_id == current_user.id,
            ConnectionTablePreference.connection_id == connection_id,
            ConnectionTablePreference.table_name == left_table,
        )
    )
    left_pref = left_result.scalar_one_or_none()
    if left_pref is None:
        print(f"[ADD JOIN] ✗ Table preference not found for {left_table} (user_id={current_user.id})")
        raise HTTPException(status_code=404, detail=f"Table preference not found: {left_table}")
    print(f"[ADD JOIN] ✓ Found left table preference for {left_table}")

    right_result = await db.execute(
        select(ConnectionTablePreference).where(
            ConnectionTablePreference.user_id == current_user.id,
            ConnectionTablePreference.connection_id == connection_id,
            ConnectionTablePreference.table_name == request.right_table,
        )
    )
    right_pref = right_result.scalar_one_or_none()
    if right_pref is None:
        print(f"[ADD JOIN] ✗ Table preference not found for {request.right_table} (user_id={current_user.id})")
        raise HTTPException(status_code=404, detail=f"Table preference not found: {request.right_table}")
    print(f"[ADD JOIN] ✓ Found right table preference for {request.right_table}")

    # Validate columns exist
    try:
        left_cols = json.loads(left_pref.columns_json) if left_pref.columns_json else {}
    except (json.JSONDecodeError, TypeError):
        left_cols = {}
    try:
        right_cols = json.loads(right_pref.columns_json) if right_pref.columns_json else {}
    except (json.JSONDecodeError, TypeError):
        right_cols = {}

    if left_cols and request.left_column not in left_cols:
        raise HTTPException(status_code=400, detail=f"Column not found in {left_table}: {request.left_column}")
    if right_cols and request.right_column not in right_cols:
        raise HTTPException(status_code=400, detail=f"Column not found in {request.right_table}: {request.right_column}")

    # Duplicate guard
    left_joins = _parse_joins(left_pref)
    for j in left_joins:
        if (
            j.get("left_table") == left_table
            and j.get("left_column") == request.left_column
            and j.get("right_table") == request.right_table
            and j.get("right_column") == request.right_column
        ):
            raise HTTPException(status_code=400, detail="This join already exists.")

    # Compatibility check (skipped when force=True)
    if not request.force:
        left_dtype = ""
        right_dtype = ""
        if left_cols and request.left_column in left_cols:
            col = left_cols[request.left_column]
            left_dtype = col.get("datatype", "") if isinstance(col, dict) else str(col)
        if right_cols and request.right_column in right_cols:
            col = right_cols[request.right_column]
            right_dtype = col.get("datatype", "") if isinstance(col, dict) else str(col)

        if left_dtype and right_dtype:
            compatible, warning_msg = await _check_join_compatibility(
                left_table, request.left_column, left_dtype,
                request.right_table, request.right_column, right_dtype,
                company_code, connection_id,
            )
            if not compatible:
                raise HTTPException(
                    status_code=409,
                    detail=JoinWarningResponse(message=warning_msg).model_dump(),
                )

    # Build join SQL and identifiers — join_id IS the content hash so it stays
    # stable across edits and matches the ID produced by table_recommendation_service.
    join_sql = f"{left_table}.{request.left_column} = {request.right_table}.{request.right_column}"
    input_hash = hashlib.md5(
        f"{left_table}:{request.left_column}:{request.right_table}:{request.right_column}".encode()
    ).hexdigest()
    join_id = input_hash
    embedding_text = (
        f"join: {left_table}.{request.left_column} → "
        f"{request.right_table}.{request.right_column} "
        f"[{request.edge_type}] | {request.join_desc or ''}"
    )

    # Full entry stored in joins_json (all fields populated — fixes the null fields bug)
    entry = {
        "join_id":      join_id,
        "left_table":   left_table,
        "right_table":  request.right_table,
        "left_column":  request.left_column,
        "right_column": request.right_column,
        "join_sql":     join_sql,
        "join_type":    request.join_type,
        "edge_type":    request.edge_type,
        "join_desc":    request.join_desc,
        "source":       "user_defined",
    }

    left_joins.append(entry)
    left_pref.joins_json = json.dumps(left_joins)
    print(f"[ADD JOIN] Updated left table ({left_table}) joins_json")

    right_joins = _parse_joins(right_pref)
    right_joins.append(entry)
    right_pref.joins_json = json.dumps(right_joins)
    print(f"[ADD JOIN] Updated right table ({request.right_table}) joins_json")

    print(f"[ADD JOIN] Committing table preference changes to DB...")
    await db.commit()
    print(f"[ADD JOIN] ✓ DB commit successful — join added to connection_table_preferences (join_id={join_id})")
    kb_record = {
        "id":          join_id,
        "type":        "join",
        "sourceagent": "user_defined",
        "version":     1,
        "structureddata": {
            "left_table":   left_table,
            "left_column":  request.left_column,
            "right_table":  request.right_table,
            "right_column": request.right_column,
            "jointype":     request.join_type,
            "joinsql":      join_sql,
            "origin":       "user_defined",
            "edgetype":     request.edge_type,
            "nullable":     True,
            "annotations": {
                "confidence_reason":  request.join_desc or "",
                "flagged_for_review": False,
            },
        },
        "embeddingtext": embedding_text,
        "metadata": {
            "tables":  [left_table, request.right_table],
            "columns": [request.left_column, request.right_column],
            "tags":    ["join", request.edge_type.lower()],
        },
        "createdat":    datetime.utcnow().isoformat() + "Z",
        "error":        None,
        "inputhash":    input_hash,
        "status":       "accepted",
        "confidence":   1.0,
        "fallbackused": False,
    }

    # 1. Qdrant upsert — synchronous so result is included in the response (Deprecated for direct un-governed write)
    qdrant_stored = False
    qdrant_error = None
    logger.warning("[DEPRECATION] Direct Qdrant upsert in add_table_join (join_id=%s, company_code=%s) is deprecated; change will be published via governed pipeline outbox.", join_id, company_code)
    print(f"[ADD JOIN] Upserting into Qdrant vector DB (join_id={join_id}, company_code={company_code})...")
    try:
        await asyncio.to_thread(
            upsert_join_point,
            join_id, company_code, connection_id,
            left_table, request.right_table,
            request.left_column, request.right_column,
            join_sql, request.join_type, request.edge_type, request.join_desc,
        )
        qdrant_stored = True
        print(f"[ADD JOIN] ✓ Upserted into Qdrant vector DB")
        logger.warning("[KB] ✓ Qdrant KB updated for join_id=%s", join_id)
    except Exception as e:
        qdrant_error = str(e)
        print(f"[ADD JOIN] ✗ Qdrant upsert FAILED: {e}")
        logger.error("[KB] ✗ Qdrant upsert FAILED for join_id=%s: %s", join_id, e)

    # 2. KB artifact record — fire-and-forget (pipeline row may not exist)
    kb_record_saved = False
    print(f"[ADD JOIN] Saving KB artifact record (input_hash={input_hash})...")
    try:
        from knowledge_base.storage.artifact_store import upsert_single_kb_record
        from config.database import db_manager
        async with db_manager.SessionLocal() as _db:
            kb_record_saved = await upsert_single_kb_record(_db, str(company_code), connection_id, kb_record)
        if kb_record_saved:
            print(f"[ADD JOIN] ✓ KB artifact record saved")
        else:
            print(f"[ADD JOIN] ⚠ KB artifact record not saved (no pipeline row — expected if pipeline hasn't run)")
            logger.info("[KB] No pipeline artifact row — KB record not persisted to DB (expected)")
    except Exception as e:
        print(f"[ADD JOIN] ✗ KB artifact record save FAILED: {e}")
        logger.error("[KB] KB record DB upsert FAILED for join %s: %s", join_id, e)

    # 3. Graph data patch — update graph_data JSON in kb_pipeline_artifacts
    graph_updated = False
    print(f"[ADD JOIN] Patching graph_data JSON (adding join edge)...")
    try:
        graph_updated = await patch_graph_for_join(db, company_code, connection_id, "add", entry, None)
        print(f"[ADD JOIN] ✓ Graph patch complete (graph_updated={graph_updated})")
    except Exception as e:
        print(f"[ADD JOIN] ✗ Graph patch FAILED (non-fatal): {e}")
        logger.warning("[KB] graph patch failed (non-fatal): %s", e)

    print(f"[ADD JOIN] ✓ Done — join_id={join_id} fully added\n")

    await db.refresh(left_pref)
    join_list = _build_join_list_response(left_table, _parse_joins(left_pref))
    return {
        "table_name": join_list.table_name,
        "outgoing":   [j.model_dump() for j in join_list.outgoing],
        "incoming":   [j.model_dump() for j in join_list.incoming],
        "storage": {
            "connection_table_preferences": True,
            "qdrant_stored":   qdrant_stored,
            "qdrant_error":    qdrant_error,
            "kb_record_saved": kb_record_saved,
            "graph_updated":   graph_updated,
        },
    }


# ---------------------------------------------------------------------------
# PATCH — edit join
# ---------------------------------------------------------------------------

@router.patch(
    "/connections/{connection_id}/table-preferences/{left_table}/joins/{join_id}",
)
async def edit_table_join(
    connection_id: int,
    left_table: str,
    join_id: str,
    request: JoinUpdateRequest,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    await _resolve_connection_for_request(db=db, current_user=current_user, connection_id=connection_id)
    company_code = getattr(current_user, "company_id", None) or ""
    table_name = left_table
    print(f"\n[EDIT JOIN] Starting edit for join_id={join_id}, connection_id={connection_id}, left_table={left_table}")
    print(f"[EDIT JOIN] ✓ Connection resolved, company_code={company_code}")

    # Fetch left table pref and locate existing entry
    left_result = await db.execute(
        select(ConnectionTablePreference).where(
            ConnectionTablePreference.user_id == current_user.id,
            ConnectionTablePreference.connection_id == connection_id,
            ConnectionTablePreference.table_name == table_name,
        )
    )
    left_pref = left_result.scalar_one_or_none()
    if left_pref is None:
        print(f"[EDIT JOIN] ✗ Table preference not found for {table_name} (user_id={current_user.id})")
        raise HTTPException(status_code=404, detail=f"Table preference not found: {table_name}")
    print(f"[EDIT JOIN] ✓ Found left table preference for {table_name}")

    left_joins = _parse_joins(left_pref)
    entry = next((j for j in left_joins if j.get("join_id") == join_id), None)
    if entry is None:
        print(f"[EDIT JOIN] ✗ Join {join_id} not found in {table_name} joins_json")
        raise HTTPException(status_code=404, detail=f"Join not found: {join_id}")
    print(f"[EDIT JOIN] ✓ Found join entry: {entry.get('left_table')}.{entry.get('left_column')} → {entry.get('right_table')}.{entry.get('right_column')}")

    # Resolve new values — fall back to existing values for anything not provided
    old_right_table = entry["right_table"]
    new_right_table  = request.right_table  if request.right_table  is not None else entry["right_table"]
    new_left_column  = request.left_column  if request.left_column  is not None else entry["left_column"]
    new_right_column = request.right_column if request.right_column is not None else entry["right_column"]
    new_join_type    = request.join_type    if request.join_type    is not None else entry["join_type"]
    new_edge_type    = request.edge_type    if request.edge_type    is not None else entry["edge_type"]
    new_join_desc    = request.join_desc    if request.join_desc    is not None else entry.get("join_desc")
    right_table_changed = new_right_table != old_right_table

    # Fetch old right table pref
    old_right_result = await db.execute(
        select(ConnectionTablePreference).where(
            ConnectionTablePreference.user_id == current_user.id,
            ConnectionTablePreference.connection_id == connection_id,
            ConnectionTablePreference.table_name == old_right_table,
        )
    )
    old_right_pref = old_right_result.scalar_one_or_none()

    # Fetch new right table pref (may be same row as old)
    if right_table_changed:
        new_right_result = await db.execute(
            select(ConnectionTablePreference).where(
                ConnectionTablePreference.user_id == current_user.id,
                ConnectionTablePreference.connection_id == connection_id,
                ConnectionTablePreference.table_name == new_right_table,
            )
        )
        new_right_pref = new_right_result.scalar_one_or_none()
        if new_right_pref is None:
            raise HTTPException(status_code=404, detail=f"Table preference not found: {new_right_table}")
    else:
        new_right_pref = old_right_pref
        if new_right_pref is None:
            raise HTTPException(status_code=404, detail=f"Table preference not found: {old_right_table}")

    # Hard-validate changed columns exist in their respective tables
    try:
        left_cols = json.loads(left_pref.columns_json) if left_pref.columns_json else {}
    except (json.JSONDecodeError, TypeError):
        left_cols = {}
    try:
        new_right_cols = json.loads(new_right_pref.columns_json) if new_right_pref.columns_json else {}
    except (json.JSONDecodeError, TypeError):
        new_right_cols = {}

    if request.left_column is not None and left_cols and new_left_column not in left_cols:
        raise HTTPException(status_code=400, detail=f"Column not found in {table_name}: {new_left_column}")
    if request.right_column is not None and new_right_cols and new_right_column not in new_right_cols:
        raise HTTPException(status_code=400, detail=f"Column not found in {new_right_table}: {new_right_column}")

    # Duplicate guard — only if identity fields changed
    if request.left_column or request.right_table or request.right_column:
        for j in left_joins:
            if j.get("join_id") != join_id and (
                j.get("left_table") == table_name
                and j.get("left_column") == new_left_column
                and j.get("right_table") == new_right_table
                and j.get("right_column") == new_right_column
            ):
                raise HTTPException(status_code=400, detail="A join with these tables and columns already exists.")

    # Compatibility check (skipped when force=True)
    if not request.force:
        left_dtype = ""
        right_dtype = ""
        if left_cols and new_left_column in left_cols:
            col = left_cols[new_left_column]
            left_dtype = col.get("datatype", "") if isinstance(col, dict) else str(col)
        if new_right_cols and new_right_column in new_right_cols:
            col = new_right_cols[new_right_column]
            right_dtype = col.get("datatype", "") if isinstance(col, dict) else str(col)

        if left_dtype and right_dtype:
            compatible, warning_msg = await _check_join_compatibility(
                table_name, new_left_column, left_dtype,
                new_right_table, new_right_column, right_dtype,
                company_code, connection_id,
            )
            if not compatible:
                raise HTTPException(
                    status_code=409,
                    detail=JoinWarningResponse(message=warning_msg).model_dump(),
                )

    # Build the updated entry — join_id is the content hash of the NEW identity fields
    # so what's stored in joins_json matches what _normalize_join will compute on next read.
    new_join_sql = f"{table_name}.{new_left_column} = {new_right_table}.{new_right_column}"
    new_join_id = hashlib.md5(
        f"{table_name}:{new_left_column}:{new_right_table}:{new_right_column}".encode()
    ).hexdigest()
    updated = {
        "join_id": new_join_id,
        "left_table": table_name,
        "right_table": new_right_table,
        "left_column": new_left_column,
        "right_column": new_right_column,
        "join_sql": new_join_sql,
        "join_type": new_join_type,
        "edge_type": new_edge_type,
        "join_desc": new_join_desc,
        "source": entry.get("source", "user_defined"),
    }

    # Update left table's joins_json
    for i, j in enumerate(left_joins):
        if j.get("join_id") == join_id:
            left_joins[i] = updated
            break
    left_pref.joins_json = json.dumps(left_joins)
    print(f"[EDIT JOIN] Updated left table ({table_name}) joins_json")

    if right_table_changed:
        # Remove from old right table
        if old_right_pref is not None:
            old_right_joins = _parse_joins(old_right_pref)
            old_right_pref.joins_json = json.dumps(
                [j for j in old_right_joins if j.get("join_id") != join_id]
            )
            print(f"[EDIT JOIN] Removed join from old right table ({old_right_table}) joins_json")
        # Append to new right table
        new_right_joins = _parse_joins(new_right_pref)
        new_right_joins.append(updated)
        new_right_pref.joins_json = json.dumps(new_right_joins)
        print(f"[EDIT JOIN] Appended join to new right table ({new_right_table}) joins_json")
    else:
        # Update in-place in same right table
        right_joins = _parse_joins(new_right_pref)
        for i, j in enumerate(right_joins):
            if j.get("join_id") == join_id:
                right_joins[i] = updated
                break
        new_right_pref.joins_json = json.dumps(right_joins)
        print(f"[EDIT JOIN] Updated join in right table ({new_right_table}) joins_json")

    print(f"[EDIT JOIN] Committing table preference changes to DB...")
    await db.commit()
    print(f"[EDIT JOIN] ✓ DB commit successful — join updated in connection_table_preferences (new join_id={new_join_id})")

    # Build updated KB record and upsert into artifact store + Qdrant
    new_input_hash = hashlib.md5(
        f"{table_name}:{new_left_column}:{new_right_table}:{new_right_column}".encode()
    ).hexdigest()
    new_embedding_text = (
        f"join: {table_name}.{new_left_column} → "
        f"{new_right_table}.{new_right_column} "
        f"[{new_edge_type}] | {new_join_desc or ''}"
    )
    updated_kb_record = {
        "id":          new_join_id,
        "type":        "join",
        "sourceagent": "user_defined",
        "version":     1,
        "structureddata": {
            "left_table":   table_name,
            "left_column":  new_left_column,
            "right_table":  new_right_table,
            "right_column": new_right_column,
            "jointype":     new_join_type,
            "joinsql":      new_join_sql,
            "origin":       "user_defined",
            "edgetype":     new_edge_type,
            "nullable":     True,
            "annotations": {
                "confidence_reason":  new_join_desc or "",
                "flagged_for_review": False,
            },
        },
        "embeddingtext": new_embedding_text,
        "metadata": {
            "tables":  [table_name, new_right_table],
            "columns": [new_left_column, new_right_column],
            "tags":    ["join", new_edge_type.lower() if new_edge_type else ""],
        },
        "createdat":    datetime.utcnow().isoformat() + "Z",
        "error":        None,
        "inputhash":    new_input_hash,
        "status":       "accepted",
        "confidence":   1.0,
        "fallbackused": False,
    }

    # Remove old KB record (different inputhash if columns/tables changed) then add updated
    old_input_hash = hashlib.md5(
        f"{table_name}:{entry.get('left_column', '')}:{old_right_table}:{entry.get('right_column', '')}".encode()
    ).hexdigest()
    kb_record_saved = False
    print(f"[EDIT JOIN] Updating KB artifact record (old_hash={old_input_hash}, new_hash={new_input_hash})...")
    try:
        from knowledge_base.storage.artifact_store import upsert_single_kb_record, delete_single_kb_record
        from config.database import db_manager
        async with db_manager.SessionLocal() as _db:
            if old_input_hash != new_input_hash:
                await delete_single_kb_record(_db, str(company_code), connection_id, old_input_hash)
                print(f"[EDIT JOIN] Deleted old KB artifact record (hash changed)")
            kb_record_saved = await upsert_single_kb_record(_db, str(company_code), connection_id, updated_kb_record)
        if kb_record_saved:
            print(f"[EDIT JOIN] ✓ KB artifact record updated")
        else:
            print(f"[EDIT JOIN] ⚠ KB artifact record not saved (no pipeline row — expected if pipeline hasn't run)")
    except Exception as e:
        print(f"[EDIT JOIN] ✗ KB artifact record update FAILED (non-fatal): {e}")
        logging.warning(f"[edit_table_join] KB artifact record update failed (non-fatal): {e}")

    qdrant_stored = False
    qdrant_error = None
    old_join_sql = entry.get("join_sql") or (
        f"{table_name}.{entry.get('left_column', '')} = {old_right_table}.{entry.get('right_column', '')}"
    )
    logger.warning("[DEPRECATION] Direct Qdrant edit in edit_table_join (join_id=%s, company_code=%s) is deprecated; change will be published via governed pipeline outbox.", join_id, company_code)
    print(f"[EDIT JOIN] Updating Qdrant vector DB (join_id={join_id} → {new_join_id}, company_code={company_code})...")
    try:
        # Delete the old Qdrant point when identity fields (tables/columns) changed.
        if old_join_sql != new_join_sql:
            try:
                await asyncio.to_thread(
                    delete_join_point,
                    join_id, company_code, connection_id,
                    table_name, old_right_table,
                    entry.get("left_column", ""), entry.get("right_column", ""),
                    old_join_sql,
                )
                print(f"[EDIT JOIN] Deleted old Qdrant point (join_sql changed)")
            except Exception as del_e:
                print(f"[EDIT JOIN] ⚠ Old Qdrant point delete failed (non-fatal): {del_e}")
                logging.warning(f"[edit_table_join] Old Qdrant point delete failed (non-fatal): {del_e}")

        await asyncio.to_thread(
            upsert_join_point,
            new_join_id, company_code, connection_id,
            table_name, new_right_table,
            new_left_column, new_right_column,
            new_join_sql, new_join_type, new_edge_type, new_join_desc,
        )
        qdrant_stored = True
        print(f"[EDIT JOIN] ✓ Upserted updated join into Qdrant vector DB")
    except Exception as e:
        qdrant_error = str(e)
        print(f"[EDIT JOIN] ✗ Qdrant upsert FAILED (DB already saved): {e}")
        logging.warning(f"[edit_table_join] Qdrant upsert failed (DB already saved): {e}")

    # Graph data patch — replace old join entry with updated one in graph_data JSON
    graph_updated = False
    print(f"[EDIT JOIN] Patching graph_data JSON (updating join edge)...")
    try:
        graph_updated = await patch_graph_for_join(db, company_code, connection_id, "update", updated, entry)
        print(f"[EDIT JOIN] ✓ Graph patch complete (graph_updated={graph_updated})")
    except Exception as e:
        print(f"[EDIT JOIN] ✗ Graph patch FAILED (non-fatal): {e}")
        logging.warning(f"[edit_table_join] graph patch failed (non-fatal): {e}")

    print(f"[EDIT JOIN] ✓ Done — join_id={join_id} → {new_join_id} fully updated\n")

    await db.refresh(left_pref)
    join_list = _build_join_list_response(table_name, _parse_joins(left_pref))
    return {
        "table_name": join_list.table_name,
        "outgoing":   [j.model_dump() for j in join_list.outgoing],
        "incoming":   [j.model_dump() for j in join_list.incoming],
        "storage": {
            "connection_table_preferences": True,
            "qdrant_stored":   qdrant_stored,
            "qdrant_error":    qdrant_error,
            "kb_record_saved": kb_record_saved,
            "graph_updated":   graph_updated,
        },
    }


# ---------------------------------------------------------------------------
# DELETE — delete join
# ---------------------------------------------------------------------------

@router.delete(
    "/connections/{connection_id}/table-preferences/{left_table}/joins/{join_id}",
)
async def delete_table_join(
    connection_id: int,
    left_table: str,
    join_id: str,
    confirm: bool = False,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    print(f"\n[DELETE JOIN] Starting deletion for join_id={join_id}, connection_id={connection_id}, left_table={left_table}")
    
    await _resolve_connection_for_request(db=db, current_user=current_user, connection_id=connection_id)
    company_code = getattr(current_user, "company_id", None) or ""
    print(f"[DELETE JOIN] ✓ Connection resolved, company_code={company_code}")

    left_result = await db.execute(
        select(ConnectionTablePreference).where(
            ConnectionTablePreference.user_id == current_user.id,
            ConnectionTablePreference.connection_id == connection_id,
            ConnectionTablePreference.table_name == left_table,
        )
    )
    left_pref = left_result.scalar_one_or_none()
    if left_pref is None:
        print(f"[DELETE JOIN] ✗ Table preference not found for {left_table} (user_id={current_user.id})")
        raise HTTPException(status_code=404, detail=f"Table preference not found: {left_table}")
    
    print(f"[DELETE JOIN] ✓ Found left table preference for {left_table}")

    entry = next((j for j in _parse_joins(left_pref) if j.get("join_id") == join_id), None)
    if entry is None:
        print(f"[DELETE JOIN] ✗ Join {join_id} not found in {left_table} joins_json")
        raise HTTPException(status_code=404, detail=f"Join not found: {join_id}")
    
    print(f"[DELETE JOIN] ✓ Found join entry: {entry.get('left_table')}.{entry.get('left_column')} → {entry.get('right_table')}.{entry.get('right_column')}")

    if not confirm:
        print(f"[DELETE JOIN] ⚠ Confirmation required (confirm=false)")
        raise HTTPException(
            status_code=409,
            detail=JoinWarningResponse(
                message=(
                    f"You are about to delete the join between "
                    f"`{entry['left_table']}` and `{entry['right_table']}`. "
                    f"This will remove it from table preferences and from the KB. "
                    f"Click Yes to confirm."
                )
            ).model_dump(),
        )

    right_table = entry["right_table"]
    right_result = await db.execute(
        select(ConnectionTablePreference).where(
            ConnectionTablePreference.user_id == current_user.id,
            ConnectionTablePreference.connection_id == connection_id,
            ConnectionTablePreference.table_name == right_table,
        )
    )
    right_pref = right_result.scalar_one_or_none()
    
    if right_pref:
        print(f"[DELETE JOIN] ✓ Found right table preference for {right_table}")
    else:
        print(f"[DELETE JOIN] ⚠ Right table preference not found for {right_table} (will skip)")

    # Remove from left table
    print(f"[DELETE JOIN] Removing join from left table ({left_table}) joins_json...")
    left_pref.joins_json = json.dumps([j for j in _parse_joins(left_pref) if j.get("join_id") != join_id])
    print(f"[DELETE JOIN] ✓ Removed from left table joins_json")

    # Remove from right table (if preference row exists)
    if right_pref is not None:
        print(f"[DELETE JOIN] Removing join from right table ({right_table}) joins_json...")
        right_joins = _parse_joins(right_pref)
        right_pref.joins_json = json.dumps([j for j in right_joins if j.get("join_id") != join_id])
        print(f"[DELETE JOIN] ✓ Removed from right table joins_json")
    else:
        print(f"[DELETE JOIN] ⚠ Skipped right table joins_json (no preference row)")

    print(f"[DELETE JOIN] Committing table preference changes to DB...")
    await db.commit()
    print(f"[DELETE JOIN] ✓ DB commit successful — join removed from connection_table_preferences")

    # Delete Qdrant KB point and KB artifact record
    input_hash = hashlib.md5(
        f"{entry.get('left_table', '')}:{entry.get('left_column', '')}:"
        f"{entry.get('right_table', '')}:{entry.get('right_column', '')}".encode()
    ).hexdigest()
    print(f"[DELETE JOIN] Computed input_hash={input_hash} for Qdrant/KB lookup")

    logger.warning("[DEPRECATION] Direct Qdrant delete in delete_table_join (join_id=%s, company_code=%s) is deprecated; change will be published via governed pipeline outbox.", join_id, company_code)
    print(f"[DELETE JOIN] Deleting from Qdrant vector DB (join_id={join_id}, company_code={company_code})...")
    try:
        await asyncio.to_thread(
            delete_join_point,
            join_id, company_code, connection_id,
            entry.get("left_table", ""),
            entry.get("right_table", ""),
            entry.get("left_column", ""),
            entry.get("right_column", ""),
            entry.get("join_sql", ""),
        )
        print(f"[DELETE JOIN] ✓ Deleted from Qdrant vector DB")
    except Exception as e:
        print(f"[DELETE JOIN] ✗ Qdrant delete FAILED (DB already updated): {e}")
        logging.warning(f"[delete_table_join] Qdrant delete failed (DB already updated): {e}")

    print(f"[DELETE JOIN] Deleting KB artifact record (input_hash={input_hash})...")
    try:
        from knowledge_base.storage.artifact_store import delete_single_kb_record
        from config.database import db_manager
        async with db_manager.SessionLocal() as _db:
            await delete_single_kb_record(_db, str(company_code), connection_id, input_hash)
        print(f"[DELETE JOIN] ✓ Deleted KB artifact record")
    except Exception as e:
        print(f"[DELETE JOIN] ✗ KB artifact record delete FAILED (non-fatal): {e}")
        logging.warning(f"[delete_table_join] KB artifact record delete failed (non-fatal): {e}")

    # Graph data patch — remove join from graph_data JSON
    print(f"[DELETE JOIN] Patching graph_data JSON (removing join edge)...")
    graph_updated = False
    try:
        graph_updated = await patch_graph_for_join(db, company_code, connection_id, "delete", None, entry)
        print(f"[DELETE JOIN] ✓ Graph patch complete (graph_updated={graph_updated})")
    except Exception as e:
        print(f"[DELETE JOIN] ✗ Graph patch FAILED (non-fatal): {e}")
        logging.warning(f"[delete_table_join] graph patch failed (non-fatal): {e}")

    print(f"[DELETE JOIN] ✓ Done — join_id={join_id} fully deleted\n")
    return {"deleted": join_id, "graph_updated": graph_updated}


@router.get("/connections/{connection_id:int}/tables/{table_name}/sample")
async def get_table_sample_data(
    connection_id: int,
    table_name: str,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
    page: int = Query(1, ge=1, description="Page number to fetch"),
    limit: int = Query(15, ge=1, le=100, description="Number of rows per page")
):
    """Get paginated data from a specific table."""
    stmt = select(Connection).where(Connection.id == connection_id)
    result = await db.execute(stmt)
    connection = result.scalar_one_or_none()
    
    if not connection:
        raise HTTPException(status_code=404, detail="Connection not found.")
    
    permission = await calculate_connection_permission(current_user, connection, db)
    if not permission:
        raise HTTPException(status_code=403, detail="Access denied")
    
    # Validate table_name to prevent SQL injection
    if not _SAFE_IDENTIFIER_RE.match(table_name):
        raise HTTPException(status_code=400, detail="Invalid table name.")
    
    try:
        offset = (page - 1) * limit
        
        # Establish connection pool if needed
        if connection_id not in connection_pool.pools:
            connection_details = {
                "type": connection.type,
                "host": connection.host,
                "port": connection.port,
                "database": connection.database,
                "username": connection.username,
                "encrypted_password": connection.encrypted_password
            }
            
            established = await connection_pool.establish_connection(
                connection_id,
                connection_details
            )
            
            if not established:
                raise HTTPException(
                    status_code=503,
                    detail="Failed to establish database connection pool."
                )
        
        def fetch_data_sync():
            # This entire function runs in a thread pool
            pool_info = connection_pool.pools[connection_id]
            db_type = connection.type.lower()

            if db_type == "mongodb":
                db_instance = pool_info["pool"][connection.database]
                collection = db_instance[table_name]

                total = collection.count_documents({})
                documents = list(collection.find().skip(offset).limit(limit))

                formatted_rows = []
                for doc in documents:
                    if "_id" in doc:
                        doc["_id"] = str(doc["_id"])
                    formatted_rows.append(doc)

                cols = list(formatted_rows[0].keys()) if formatted_rows else []
                return formatted_rows, cols, total

            # Use sync context manager since we're in a thread
            with pool_info["pool"].connect() as pool_conn:
                if db_type in ["postgresql", "mysql"]:
                    if connection.type.lower() == "postgresql":
                        schema_name = connection.schema_name if hasattr(connection, 'schema_name') else None
                        if schema_name:
                             if not _SAFE_IDENTIFIER_RE.match(schema_name):
                                 raise ValueError("Invalid schema name.")
                             table_ref = f'"{schema_name}"."{table_name}"'
                        else:
                             table_ref = f'"{table_name}"'
                        
                        count_query = text(f"SELECT COUNT(*) as total FROM {table_ref}")
                        count_result = pool_conn.execute(count_query)
                        total = count_result.scalar()
                        
                        data_query = text(f"SELECT * FROM {table_ref} LIMIT :limit OFFSET :offset")
                        data_result = pool_conn.execute(data_query, {"limit": limit, "offset": offset})
                        rows = data_result.mappings().all()
                        cols = list(rows[0].keys()) if rows else []
                        
                        # Format dates
                        formatted_rows = []
                        for row in rows:
                            new_row = {}
                            for key, value in row.items():
                                if isinstance(value, (datetime, date)):
                                    new_row[key] = value.strftime("%a, %d %b %Y, %I:%M %p")
                                else:
                                    new_row[key] = value
                            formatted_rows.append(new_row)
                        
                        return formatted_rows, cols, total
                        
                    elif connection.type.lower() == "mysql":
                        raw_conn = pool_conn.connection
                        data, cols = get_mysql_table_data(raw_conn, table_name, limit, offset)
                        # Safe: table_name already validated by _SAFE_IDENTIFIER_RE
                        cursor = raw_conn.cursor()
                        cursor.execute(f"SELECT COUNT(*) as total FROM `{table_name}`")
                        total_res = cursor.fetchone()
                        total = total_res['total'] if isinstance(total_res, dict) else total_res[0]
                        cursor.close()
                        return data, cols, total
        
        data, columns, total_rows = await asyncio.to_thread(fetch_data_sync)
        
        return {
            "data": data,
            "columns": columns,
            "page": page,
            "limit": limit,
            "total_rows": total_rows,
            "total_pages": (total_rows + limit - 1) // limit if total_rows else 1
        }
        
    except MavenDBAccessRestrictedError:
        raise
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error fetching table sample for connection {connection_id}, table {table_name}: {e}")
        raise HTTPException(status_code=500, detail="Failed to fetch table data.")
