import asyncio
import logging
import uuid
from fastapi import FastAPI, HTTPException, Depends, Query, WebSocket, WebSocketDisconnect, status, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from fastapi.staticfiles import StaticFiles
from sqlalchemy import text
from pymongo import MongoClient
from datetime import datetime, timezone
from contextlib import asynccontextmanager
from pathlib import Path
import redis.asyncio as redis
from sqlalchemy.ext.asyncio import AsyncSession

from config.settings import *  
from config.database import get_db, db_manager
try:
    from models import *
    from schemas import *
except ImportError:
    from .models import *
    from .schemas import *

logger = logging.getLogger(__name__)
from routers.auth import router as auth_router
from routers.users import router as users_router
from routers.rbac import router as rbac_router
from routers.connections import router as connections_router
from routers.connection_groups import router as connection_groups_router
from routers.dashboards import router as dashboards_router
from routers.superadmin import router as superadmin_router
from routers.reports import router as reports_router
from routers.admin_audit import router as admin_audit_router
from routers.chat import router as chat_router
from routers.shopify import (
    router as shopify_router,
    shopify_details_stream,
    trigger_airbyte_sync,
)
from routers.charts import router as charts_router
from routers.alerts import router as alerts_router
from routers.forecasting import router as forecasting_router
from routers.ai_engine import router as ai_engine_router
from routers.insights import router as insights_router
from routers.feedback import router as feedback_router
from routers.admin_knowledge import router as admin_knowledge_router
from routers.admin_playground import router as admin_playground_router
from routers.admin_playground import router as admin_playground_router
from routers.personas import router as personas_router
from routers.tasks import router as tasks_router
from routers.kb_creator import router as kb_creator_router
from routers.kb_testing import router as kb_testing_router
from routers.hitl import router as hitl_router
from routers.admin_playground import router as admin_playground_router
from routers.agent_runs import router as agent_runs_router
from nlsql.router import router as nlsql_router
from routers.export_import import router as export_import_router
from routers.readable_export import router as readable_export_router
from routers.request_logs import router as request_logs_router
from routers.intent_logs import router as intent_logs_router
from routers.learning_intents_review import router as learning_intents_review_router
from onboard_company.router import router as onboard_company_router
from document_intelligence.router import router as document_intelligence_router
from metakb.router import router as metakb_router
from routers.dashboard_ai import router as dashboard_ai_router
from proactive_engine.api import router as proactive_engine_router
from proactive_engine.tracing import install_engine_logger
from routers.report_ai import router as report_ai_router
from core.runtime_role import (
    get_app_runtime_role,
    is_api_runtime_role,
    is_background_runtime_role,
)

from services.cache import redis_manager
from core.websocket_manager import ws_manager
from core.maven_db_guard import MavenDBAccessRestrictedError, MAVEN_DB_RESTRICTED_PAYLOAD
from core.logging_filters import (
    install_document_intelligence_decision_logger,
    install_sensitive_query_param_filter,
)
from services.runtime_bootstrap import (
    initialize_application_runtime,
    shutdown_application_runtime,
)

install_sensitive_query_param_filter()
install_document_intelligence_decision_logger()
install_engine_logger()


@asynccontextmanager
async def lifespan(app: FastAPI):
    runtime_role = get_app_runtime_role()
    logger.info("Starting application runtime with APP_RUNTIME_ROLE=%s", runtime_role)
    runtime_state = await initialize_application_runtime(
        enable_background_jobs=is_background_runtime_role(runtime_role),
        enable_vector_bootstrap=is_api_runtime_role(runtime_role),
    )

    yield

    await shutdown_application_runtime(runtime_state)


# FastAPI Application
app = FastAPI(lifespan=lifespan,title= "Database Connection Manager")


@app.exception_handler(MavenDBAccessRestrictedError)
async def maven_db_access_restricted_handler(
    request: Request,
    exc: MavenDBAccessRestrictedError,
):
    return JSONResponse(status_code=423, content=MAVEN_DB_RESTRICTED_PAYLOAD)

# Public uploads (e.g. /uploads/companies/<company_code>/logo.png)
Path("uploads").mkdir(parents=True, exist_ok=True)
app.mount("/uploads", StaticFiles(directory="uploads"), name="uploads")

# Configure CORS
app.add_middleware(
    CORSMiddleware,
    allow_origins=[
        "http://localhost:30034",
        "https://localhost:30034",
        "http://127.0.0.1:30034",
        "https://127.0.0.1:30034",
        "http://localhost:30036",
        "https://localhost:30036",
        "http://127.0.0.1:30036",
        "https://127.0.0.1:30036",
        "http://localhost:5173",
        FRONTEND_URL,
        "https://spxbiai.uatsparxit.xyz",
        "https://spxbiai.devsparxit.com",
        "https://newspxbiai.devsparxit.com",
    ],
    allow_credentials=True,
    allow_methods=["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"],
    allow_headers=["Authorization", "Content-Type", "X-User-Timezone", "X-User-Localtime", "X-User-Offset-Minutes"],
    allow_origin_regex=WORKSPACE_CORS_ORIGIN_REGEX,
)

# Capture user timezone info from headers so downstream routes/agents can use it.
@app.middleware("http")
async def inject_user_time_context(request: Request, call_next):
    # Prefer explicit headers; fallback to query params (tz/lt/offset) for clients
    # that cannot easily inject custom headers on all transports.
    user_tz = (
        request.headers.get("X-User-Timezone")
        or request.query_params.get("tz")
        or "UTC"
    )
    user_localtime = (
        request.headers.get("X-User-Localtime")
        or request.query_params.get("lt")
    )
    user_offset_minutes = (
        request.headers.get("X-User-Offset-Minutes")
        or request.query_params.get("offset")
    )

    # Fallbacks to server time/offset if headers are missing or malformed
    now_utc = datetime.now(timezone.utc)
    if not user_localtime:
        user_localtime = now_utc.isoformat()

    try:
        offset_minutes = int(user_offset_minutes) if user_offset_minutes is not None else 0
    except ValueError:
        offset_minutes = 0

    request.state.user_tz = user_tz
    request.state.user_localtime = user_localtime
    request.state.user_offset_minutes = offset_minutes

    response = await call_next(request)
    return response


# Request lifecycle tracking — records auth timing, agent-node timing, and
# overall request duration for every non-health/non-static endpoint.
_LIFECYCLE_SKIP_PREFIXES = ("/health", "/docs", "/redoc", "/openapi.json", "/uploads/")

@app.middleware("http")
async def request_lifecycle_middleware(request: Request, call_next):
    path = request.url.path
    if any(path.startswith(p) for p in _LIFECYCLE_SKIP_PREFIXES):
        return await call_next(request)

    from services.request_lifecycle_logger import LifecycleContext, set_lifecycle, persist_lifecycle

    client_ip = request.client.host if request.client else None
    forwarded = request.headers.get("X-Forwarded-For")
    if forwarded:
        client_ip = forwarded.split(",")[0].strip()

    start_time = datetime.now(timezone.utc)
    ctx = LifecycleContext(
        request_id=str(uuid.uuid4()),
        endpoint=path,
        method=request.method,
        start_time=start_time,
        ip_address=client_ip,
    )
    set_lifecycle(ctx)
    request.state.request_id = ctx.request_id
    request.state.lifecycle = ctx

    response = await call_next(request)

    # Wrap the body iterator so we capture the true end time for streaming
    # responses (SSE), where the body finishes well after call_next returns.
    original_body = response.body_iterator

    async def _tracked_body():
        try:
            async for chunk in original_body:
                yield chunk
        finally:
            ctx.end_time = datetime.now(timezone.utc)
            ctx.duration_ms = (ctx.end_time - start_time).total_seconds() * 1000
            ctx.status_code = response.status_code
            asyncio.create_task(persist_lifecycle(ctx))

    response.body_iterator = _tracked_body()
    return response


# Register Routers
app.include_router(auth_router)
app.include_router(users_router)
app.include_router(rbac_router)
app.include_router(superadmin_router)
app.include_router(admin_audit_router)
app.include_router(connections_router)
app.include_router(connection_groups_router)
app.include_router(dashboards_router)
app.include_router(reports_router)
app.include_router(charts_router)
app.include_router(alerts_router)
app.include_router(shopify_router)
app.include_router(chat_router)
app.include_router(forecasting_router)
app.include_router(ai_engine_router)
app.include_router(insights_router)
app.include_router(feedback_router)
app.include_router(admin_knowledge_router)
app.include_router(personas_router)
app.include_router(tasks_router)
app.include_router(kb_creator_router)
app.include_router(kb_testing_router)
app.include_router(hitl_router)
app.include_router(admin_playground_router)
app.include_router(agent_runs_router)
app.include_router(nlsql_router)
app.include_router(export_import_router)
app.include_router(readable_export_router)
app.include_router(request_logs_router)
app.include_router(intent_logs_router)
app.include_router(learning_intents_review_router)
app.include_router(onboard_company_router)
app.include_router(document_intelligence_router)
app.include_router(metakb_router)
app.include_router(dashboard_ai_router)
app.include_router(report_ai_router)
app.include_router(proactive_engine_router)

# ---------------------------------------------------------------------------
# Backward-compatible alias routes
# The frontend calls these legacy paths; they delegate to the shopify router.
# ---------------------------------------------------------------------------
app.add_api_route(
    "/shopify-details-stream",
    shopify_details_stream,
    methods=["POST"],
    tags=["Shopify"],
)
app.add_api_route(
    "/airbyte/sync/{connection_id}",
    trigger_airbyte_sync,
    methods=["POST"],
    tags=["Shopify"],
)
# ============ RBAC Permission Resolver ============
# Permission Hierarchy (Higher index = higher privilege)
from utils.permissions import calculate_effective_permission

# Helper Functions for Encryption/ Decryption


def create_mongodb_connection(host, port, database, username=None, password=None):
    """Create MongoDB connection with proper authentication handling."""
    import urllib.parse
    has_credentials = username and password and username.strip() and password.strip()

    if has_credentials:
        encoded_username = urllib.parse.quote_plus(username)
        encoded_password = urllib.parse.quote_plus(password)
        auth_sources = ['admin', database, 'local']

        for auth_source in auth_sources:
            client = None
            try:
                connection_string = f"mongodb://{encoded_username}:{encoded_password}@{host}:{port}/{database}?authSource={auth_source}"
                logger.debug(f"Trying MongoDB connection with authSource={auth_source}")
                client = MongoClient(connection_string, serverSelectionTimeoutMS=5000)
                client.admin.command('ping')
                logger.info(f"MongoDB connection successful with authSource={auth_source}")
                return client, connection_string
            except Exception as e:
                logger.debug(f"MongoDB auth failed with authSource={auth_source}: {e}")
                if client:
                    client.close()
                continue

        raise ConnectionError("All MongoDB authentication sources failed. Check credentials.")
    else:
        connection_string = f"mongodb://{host}:{port}/{database}"
        client = MongoClient(connection_string, serverSelectionTimeoutMS=10000)
        client.admin.command('ping')
        logger.info("MongoDB connection successful (no auth).")
        return client, connection_string


# API Endpoints

# Health Check Endpoint
@app.get("/health/live", tags=["Health"])
async def liveness_check():
    """Process liveness only; does not depend on external services."""
    return {"status": "alive", "timestamp": datetime.now(timezone.utc).isoformat()}


@app.get("/health/ready", tags=["Health"])
async def readiness_check():
    """Bounded readiness check for core runtime dependencies."""
    import httpx

    from config.settings import QDRANT_API_KEY, QDRANT_MODE, QDRANT_URL
    from services.job_queue import celery_app

    async def _database_ready() -> None:
        async with db_manager.SessionLocal() as session:
            await session.execute(text("SELECT 1"))

    async def _redis_ready() -> None:
        if redis_manager.redis_client is None:
            raise RuntimeError("Redis client is unavailable")
        await redis_manager.redis_client.ping()

    def _broker_ready() -> None:
        with celery_app.connection_for_read() as connection:
            connection.ensure_connection(max_retries=0, timeout=3)

    async def _qdrant_ready() -> None:
        mode = str(QDRANT_MODE or "remote").strip().lower()
        if mode in {"memory", "in-memory"}:
            return
        if mode != "remote" or not QDRANT_URL:
            raise RuntimeError("Remote Qdrant is not configured")
        headers = {"api-key": QDRANT_API_KEY} if QDRANT_API_KEY else None
        async with httpx.AsyncClient(timeout=3, headers=headers) as client:
            response = await client.get(f"{QDRANT_URL.rstrip('/')}/collections")
            response.raise_for_status()

    checks = await asyncio.gather(
        asyncio.wait_for(_database_ready(), timeout=3),
        asyncio.wait_for(_redis_ready(), timeout=3),
        asyncio.wait_for(asyncio.to_thread(_broker_ready), timeout=4),
        asyncio.wait_for(_qdrant_ready(), timeout=4),
        return_exceptions=True,
    )
    names = ("database", "redis", "broker", "qdrant")
    failures = [name for name, result in zip(names, checks) if isinstance(result, Exception)]
    if failures:
        raise HTTPException(
            status_code=503,
            detail={"status": "not_ready", "failed_dependencies": failures},
        )
    return {
        "status": "ready",
        "dependencies": {name: "connected" for name in names},
        "timestamp": datetime.now(timezone.utc).isoformat(),
    }


@app.get('/health')
async def health_check(db: AsyncSession = Depends(get_db)):
    """Health check endpoint that tests the main application's database connection."""
    try:
        await db.execute(text("SELECT 1"))
        return {
            "status": "healthy", 
            "timestamp": datetime.now().isoformat(),
            "database": "connected"
        }
    except Exception as e:
        logger.error(f"Health check failed: {e}")
        raise HTTPException(status_code=503, detail="Database connection unhealthy")

@app.get("/health/redis", tags=["Health"])
async def redis_health_check():
    """
    Check Redis connection health and get basic info
    """
    if not redis_manager.redis_client:
        raise HTTPException(
            status_code=503, 
            detail="Redis client not configured or connection failed at startup"
        )
    
    try:
        # Test connection
        await redis_manager.redis_client.ping()
        
        # Get Redis info
        info = await redis_manager.redis_client.info()
        
        return {
            "status": "healthy",
            "redis": "connected"
        }
    except redis.ConnectionError:
        raise HTTPException(
            status_code=503, 
            detail="Redis connection error"
        )
    except Exception:
        raise HTTPException(
            status_code=500, 
            detail="Redis health check failed"
        )


@app.get("/health/cache-stats", tags=["Health"])
async def get_cache_stats():
    """
    Get Redis cache statistics for schema caching.
    Returns count of cached table names and schemas.
    """
    if not redis_manager.redis_client:
        raise HTTPException(
            status_code=503, 
            detail="Redis client not configured"
        )
    
    try:
        from config.settings import CACHE_PREFIX_TABLE_NAMES, CACHE_PREFIX_TABLE_SCHEMA
        
        # Count table names cache entries
        table_names_keys = []
        async for key in redis_manager.redis_client.scan_iter(match=f"{CACHE_PREFIX_TABLE_NAMES}*"):
            table_names_keys.append(key)
        
        # Count table schema cache entries
        schema_keys = []
        async for key in redis_manager.redis_client.scan_iter(match=f"{CACHE_PREFIX_TABLE_SCHEMA}*"):
            schema_keys.append(key)
        
        # Get total Redis memory info
        info = await redis_manager.redis_client.info()
        used_memory = info.get("used_memory_human", "N/A")
        total_keys = info.get("db0", {}).get("keys", 0) if isinstance(info.get("db0"), dict) else 0
        
        # Get sample of cached connections
        sample_connections = {}
        for key in table_names_keys[:5]:  # Sample first 5
            try:
                data = await redis_manager.redis_client.get(key)
                if data:
                    table_names = json.loads(data)
                    sample_connections[key.decode() if isinstance(key, bytes) else key] = len(table_names)
            except Exception:
                pass
        
        return {
            "status": "success",
            "cache_stats": {
                "table_names_cache_entries": len(table_names_keys),
                "table_schema_cache_entries": len(schema_keys),
                "total_cache_entries": len(table_names_keys) + len(schema_keys),
                "redis_used_memory": used_memory,
                "redis_total_keys": total_keys,
                "sample_connections": sample_connections,
            },
            "cache_keys": {
                "table_names_prefix": CACHE_PREFIX_TABLE_NAMES,
                "table_schema_prefix": CACHE_PREFIX_TABLE_SCHEMA,
            }
        }
    except Exception as e:
        logger.exception("Cache stats retrieval failed")
        raise HTTPException(
            status_code=500, 
            detail=f"Cache stats retrieval failed: {str(e)}"
        )


@app.get("/health/db-documents", tags=["Health"])
async def check_db_documents(company_code: str = "MAVEN"):
    """Check if SOP documents exist in the database for a given company code."""
    try:
        from services.document_context import _load_db_rows, get_raw_document_text, get_company_context_block
        from config.database import db_manager
        
        logger.info(f"Checking documents for company_code={company_code}...")
        
        # Ensure database is initialized
        if db_manager.SessionLocal is None:
            logger.warning("Database not initialized, initializing now...")
            await db_manager.initialize_connection()
        
        # Fetch documents using the same approach as nlsql.agent_core
        async with db_manager.SessionLocal() as db_session:
            # Method 1: get_raw_document_text
            raw_doc_text = await get_raw_document_text(db_session, company_code)
            
            # Method 2: get_company_context_block
            company_context = await get_company_context_block(db_session, company_code)
            
            # Method 3: _load_db_rows
            config, documents, onboarding = await _load_db_rows(db_session, company_code=company_code)
            
            doc_info = []
            for doc in documents:
                doc_text = (doc.context or "").strip()
                doc_info.append({
                    "id": doc.id,
                    "file_name": doc.file_name,
                    "file_url": doc.file_url,
                    "context_status": doc.context_status,
                    "context_length": len(doc_text),
                    "has_content": bool(doc_text and doc_text != "[VECTORIZED IN QDRANT]"),
                })
            
            config_text = (config.config_file_context or "").strip() if config else ""
            onboarding_desc = (onboarding.organization_description or "").strip() if onboarding else ""
            
            return {
                "status": "success",
                "company_code": company_code,
                "sources": {
                    "raw_document_text": {
                        "length": len(raw_doc_text),
                        "has_content": bool(raw_doc_text),
                        "source": "OrganizationOnboardingProfile.organization_description"
                    },
                    "company_context_block": {
                        "length": len(company_context),
                        "has_content": bool(company_context),
                        "source": "Qdrant vector search + onboarding"
                    },
                    "config_file_context": {
                        "length": len(config_text),
                        "has_content": bool(config_text and config_text != "[VECTORIZED IN QDRANT]"),
                        "source": "CompanyConfig.config_file_context"
                    },
                    "onboarding_description": {
                        "length": len(onboarding_desc),
                        "has_content": bool(onboarding_desc),
                        "source": "OrganizationOnboardingProfile.organization_description"
                    }
                },
                "company_config_documents": {
                    "total_count": len(documents),
                    "documents": doc_info,
                },
                "total_content_length": len(raw_doc_text) + len(company_context) + len(config_text) + sum(len((d.context or "").strip()) for d in documents),
            }
    except Exception as e:
        logger.exception(f"Failed to check documents for {company_code}")
        import traceback
        return {
            "status": "error",
            "company_code": company_code,
            "error": str(e),
            "traceback": traceback.format_exc(),
        }


# WebSocket Endpoint (Handshake & Auth)
@app.websocket("/ws/notifications")
async def websocket_endpoint(websocket: WebSocket, token: str = Query(...)):
    """Real-time alert notifications via WebSocket."""
    from services.auth_session_service import authenticate_access_token

    user_id = None
    # Authenticate BEFORE accepting the socket (AUTH-001).
    try:
        if db_manager.SessionLocal is None:
            await db_manager.initialize_connection()
        async with db_manager.SessionLocal() as db:
            user = await authenticate_access_token(
                db,
                token,
                ip=websocket.client.host if websocket.client else None,
                record_denials=True,
            )
            user_id = user.id
    except HTTPException:
        try:
            await websocket.close(code=status.WS_1008_POLICY_VIOLATION)
        except Exception:
            pass
        return
    except Exception as e:
        logger.error(f"WebSocket auth error: {e}")
        try:
            await websocket.close(code=status.WS_1008_POLICY_VIOLATION)
        except Exception:
            pass
        return

    try:
        await websocket.accept()
    except Exception as e:
        logger.error(f"Failed to accept WebSocket: {e}")
        return

    try:
        await ws_manager.connect(user_id, websocket)

        # Keep-alive loop
        while True:
            data = await websocket.receive_text()
            if data == "ping":
                await websocket.send_text("pong")

    except WebSocketDisconnect:
        if user_id:
            await ws_manager.disconnect(user_id, websocket)
    except Exception as e:
        logger.error(f"WebSocket error for user {user_id}: {e}")
        if user_id:
            await ws_manager.disconnect(user_id, websocket)
        try:
            await websocket.close()
        except Exception:
            pass
