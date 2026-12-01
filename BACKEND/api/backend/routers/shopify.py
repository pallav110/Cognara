from fastapi import APIRouter, Depends, HTTPException, Request
from sqlalchemy.orm import Session, selectinload
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession
from typing import Optional, List, Any
import re
import math
import json
import hmac
import hashlib
import asyncio
from datetime import datetime

from config.database import get_db
from config.settings import (
    SHOPIFY_ALLOWED_TABLE_PREFIXES, 
    PG_HOST, PG_PORT, PG_DATABASE, PG_USER, PG_PASSWORD,
    _shopify_prefix_filter
)
from models import Connection, ShopifyInstallation, ShopifyIngestion, User
from utils.encryption import encrypt_password
from utils.db_helpers import sanitize_shop_to_slug, get_pg_connection, get_postgres_tables_by_schema
from utils.report_helpers import convert_decimals_for_json
from core.dependencies import get_current_user
from fastapi.responses import RedirectResponse, StreamingResponse
from fastapi import Query
from psycopg2.extras import RealDictCursor
import urllib.parse
import httpx
from services.airbyte import (
    create_or_get_shopify_source,
    get_or_create_postgres_destination, 
    create_or_get_connection,
    airbyte_request,
    _airbyte_post
)
from core.connection_pool import connection_pool
from schemas import (
    ShopifyIngestionPublic,
    ShopifyTableResponse,
    ShopifyTableDetailResponse,
    ShopifyTableSampleResponse,
    AirbyteCheckResponse,
    ShopifyInstallationPublic
)
from config.settings import DBT_SOURCE_DB
from services.runtime_settings import (
    get_airbyte_runtime_config,
    get_dbt_run_url,
    get_shopify_runtime_config,
)
from services.cache import redis_manager
from services.chart_refresh_connection_skip import (
    probe_connection_for_refresh,
    record_connection_refresh_failure,
    record_connection_refresh_success,
    sanitize_error_message,
)

# Initialize Router
router = APIRouter(prefix="/shopify", tags=["Shopify"])

# =============================================================================
# Helper Functions
# =============================================================================

def _shopify_runtime_config() -> dict:
    return get_shopify_runtime_config()


def _airbyte_runtime_config() -> dict:
    return get_airbyte_runtime_config()

def is_valid_shop_domain(shop: str) -> bool:
    if not shop:
        return False
    return shop.endswith('.myshopify.com') and len(shop) < 255

def validate_shopify_hmac(query_params: dict, secret: str) -> bool:
    provided_hmac = query_params.get('hmac')
    if not provided_hmac:
        return False
    # Create message from sorted key=value pairs excluding 'hmac'
    message_parts = []
    for key in sorted(k for k in query_params.keys() if k != 'hmac'):
        value = query_params[key]
        message_parts.append(f"{key}={value}")
    message = "&".join(message_parts)
    digest = hmac.new(secret.encode('utf-8'), message.encode('utf-8'), hashlib.sha256).hexdigest()
    # Timing-safe compare
    return hmac.compare_digest(digest, provided_hmac)

def _sanitize_shop_slug(value: Optional[str]) -> str:
    if not value:
        return ""
    cleaned = value.strip()
    if cleaned.lower().startswith("shopify -"):
        cleaned = cleaned.split("Shopify -", 1)[1].strip()
    return sanitize_shop_to_slug(cleaned)

def qualify_shopify_tables_in_sql(sql: str, schema: str) -> str:
    """
    Ensure all references to dim_/fct_ tables are fully qualified with the shop schema.
    """
    if not schema or not sql:
        return sql
    
    def replace_quoted(match):
        table_name = match.group(1)
        return f'"{schema}"."{table_name}"'
    
    def replace_unquoted(match):
        table_name = match.group(1)
        return f'"{schema}"."{table_name}"'
    
    prefix_regex = "|".join(re.escape(prefix) for prefix in SHOPIFY_ALLOWED_TABLE_PREFIXES)
    quoted_pattern = re.compile(rf'(?<!\.)"(({prefix_regex})[^"]+)"')
    unquoted_pattern = re.compile(rf'(?<![A-Za-z0-9_".])(({prefix_regex})[A-Za-z0-9_]+)')
    
    sql = quoted_pattern.sub(replace_quoted, sql)
    sql = unquoted_pattern.sub(replace_unquoted, sql)
    return sql

async def get_shopify_schema_for_user(user_id: int, shop: Optional[str] = None, db: Optional[AsyncSession] = None) -> Optional[str]:
    """
    Get the schema name for a user's Shopify installation.
    If shop is provided, returns schema for that specific shop.
    If shop is None, returns the first active installation's schema.
    This is useful for AI models to know which schema to query for analytics.
    """
    if db is None:
        # If db is not provided, we need to get it from dependency
        # This is a helper function, so it's better to pass db explicitly
        return None
    
    if shop:
        stmt = (
            select(ShopifyIngestion.schema_name)
            .join(ShopifyInstallation, ShopifyIngestion.installation_id == ShopifyInstallation.id)
            .where(
                ShopifyInstallation.user_id == user_id,
                ShopifyInstallation.shop == shop,
                ShopifyIngestion.status == "active"
            )
        )
    else:
        stmt = (
            select(ShopifyIngestion.schema_name)
            .join(ShopifyInstallation, ShopifyIngestion.installation_id == ShopifyInstallation.id)
            .where(
                ShopifyInstallation.user_id == user_id,
                ShopifyIngestion.status == "active"
            )
            .limit(1)
        )
    
    result = await db.execute(stmt)
    schema = result.scalar_one_or_none()
    return schema

async def create_shopify_connection_entry(
    user_id: int,
    shop: str,
    schema_name: str,
    db: AsyncSession
) -> Connection:
    """Create a Connection entry so Shopify appears in connections list"""
    connection_name = f"Shopify - {shop}"
    
    stmt = select(Connection).where(
        Connection.user_id == user_id,
        Connection.connection_name == connection_name
    )
    result = await db.execute(stmt)
    existing = result.scalar_one_or_none()
    
    if existing:
        existing.host = PG_HOST
        existing.port = PG_PORT
        existing.database = PG_DATABASE
        existing.username = PG_USER
        existing.encrypted_password = encrypt_password(PG_PASSWORD)
        existing.schema_name = schema_name
        existing.type = "postgresql"
        # A Shopify connection is usable only after its Postgres destination is
        # reachable.  Do not retain a stale optimistic status while it is being
        # reprovisioned.
        existing.isConnected = 0
        connection = existing
        print(f"✓ Updated existing connection entry: {connection_name}")
    else:
        connection = Connection(
            type="postgresql",
            connection_name=connection_name,
            host=PG_HOST,
            port=PG_PORT,
            database=PG_DATABASE,
            username=PG_USER,
            encrypted_password=encrypt_password(PG_PASSWORD),
            user_id=user_id,
            schema_name=schema_name,
            isConnected=0
        )
        db.add(connection)
        print(f"✓ Created new connection entry: {connection_name}")
    
    await db.commit()
    await db.refresh(connection)
    return connection


async def verify_shopify_connection_entry(
    connection: Connection,
    db: AsyncSession,
) -> bool:
    """Persist source health only after the Shopify destination is reachable."""
    try:
        established = await connection_pool.establish_connection(
            connection.id,
            {
                "type": connection.type,
                "host": connection.host,
                "port": connection.port,
                "database": connection.database,
                "username": connection.username,
                "encrypted_password": connection.encrypted_password,
                "schema_name": connection.schema_name,
                "ssl_mode": connection.ssl_mode or "prefer",
                "is_read_only": True,
                "statement_timeout_ms": connection.statement_timeout_ms or 30000,
            },
        )
        if not established:
            raise ConnectionError("could not establish the Shopify destination connection")

        probe_ok, probe_error = await probe_connection_for_refresh(connection)
        if not probe_ok:
            raise probe_error or ConnectionError("Shopify destination probe failed")

        await record_connection_refresh_success(
            db,
            connection.id,
            redis_client=redis_manager.redis_client,
        )
        return True
    except Exception as exc:
        await record_connection_refresh_failure(
            db,
            connection.id,
            sanitize_error_message(exc),
            redis_client=redis_manager.redis_client,
        )
        return False

async def get_shopify_allowed_tables(connection: Connection, pool_info: dict) -> tuple[list[str], Optional[str]]:
    """
    Resolve the Postgres schema that exactly matches the shop name and return its analytics tables (prefixed with dim_/fct_).
    Returns (tables, resolved_schema_name).
    """
    connection_id = getattr(connection, "id", None)
    if not pool_info:
        print(f"[DEBUG] get_shopify_allowed_tables skipped: no pool for connection {connection_id}")
        return [], None
    
    connection_name = getattr(connection, "connection_name", "") or ""
    configured_schema = getattr(connection, "schema_name", None)
    if configured_schema:
        target_schema = configured_schema.strip().strip('"')
    else:
        shop_identifier = connection_name.split("Shopify -", 1)[1].strip() if "Shopify -" in connection_name else connection_name
        target_schema = _sanitize_shop_slug(shop_identifier)
    if not target_schema:
        print(f"[DEBUG] Could not derive schema from connection name '{connection_name}' (id={connection_id})")
        return [], None
    
    print(f"[DEBUG] Shopify exact schema for connection {connection_id}: '{target_schema}'")
    
    def fetch_tables(schema: str) -> list[str]:
        with pool_info["pool"].connect() as pool_conn:
            result = pool_conn.execute(
                text(
                    """
                    SELECT table_name
                    FROM information_schema.tables
                    WHERE table_schema = :schema_name
                      AND {prefix_filter}
                    ORDER BY table_name
                    """.format(prefix_filter=_shopify_prefix_filter("table_name"))
                ),
                {"schema_name": schema}
            )
            tables = [row[0] for row in result]
            if tables:
                return tables
            
            # Fallback to pg_catalog.pg_tables (some roles restrict information_schema)
            fallback = pool_conn.execute(
                text(
                    """
                    SELECT tablename
                    FROM pg_catalog.pg_tables
                    WHERE schemaname = :schema_name
                      AND {prefix_filter}
                    ORDER BY tablename
                    """.format(prefix_filter=_shopify_prefix_filter("tablename"))
                ),
                {"schema_name": schema}
            )
            return [row[0] for row in fallback]
    
    print(f"[DEBUG] Fetching Shopify dim/fct tables for connection {connection_id} schema '{target_schema}'")
    tables = await asyncio.to_thread(fetch_tables, target_schema)
    print(
        f"[DEBUG] Found {len(tables)} dim/fct tables for connection {connection_id} "
        f"under schema '{target_schema}': {', '.join(tables) if tables else 'NONE'}"
    )
    return tables, target_schema

async def ensure_postgres_tables(schema_name: str) -> None:
    ddl_products = f"""
    CREATE TABLE IF NOT EXISTS "{schema_name}".products (
        id BIGINT PRIMARY KEY,
        title TEXT,
        product_type TEXT,
        vendor TEXT,
        status TEXT,
        raw JSONB,
        updated_at TIMESTAMPTZ
    );
    """
    ddl_customers = f"""
    CREATE TABLE IF NOT EXISTS "{schema_name}".customers (
        id BIGINT PRIMARY KEY,
        email TEXT,
        first_name TEXT,
        last_name TEXT,
        state TEXT,
        total_spent NUMERIC,
        orders_count INT,
        raw JSONB,
        updated_at TIMESTAMPTZ
    );
    """
    ddl_orders = f"""
    CREATE TABLE IF NOT EXISTS "{schema_name}".orders (
        id BIGINT PRIMARY KEY,
        name TEXT,
        email TEXT,
        financial_status TEXT,
        fulfillment_status TEXT,
        total_price NUMERIC,
        currency TEXT,
        processed_at TIMESTAMPTZ,
        raw JSONB,
        updated_at TIMESTAMPTZ
    );
    """
    conn = None
    try:
        conn = await get_pg_connection()
        conn.autocommit = True

        def db_work(conn):
            with conn.cursor() as cur:
                cur.execute(ddl_products)
                cur.execute(ddl_customers)
                cur.execute(ddl_orders)
        
        await asyncio.to_thread(db_work, conn)

    except Exception as e:
        print(f"Error ensuring tables for schema {schema_name}: {e}")
        raise
    finally:
        if conn:
            conn.close()

async def ensure_postgres_schema_for_shop(shop_domain: str) -> str:
    schema_name = sanitize_shop_to_slug(shop_domain)
    
    conn = None
    try:
        conn = await get_pg_connection()
        conn.autocommit = True

        def db_work(conn):
            with conn.cursor() as cur:
                cur.execute(f"CREATE SCHEMA IF NOT EXISTS \"{schema_name}\";")
        
        await asyncio.to_thread(db_work, conn)
        
        await ensure_postgres_tables(schema_name)
        
        return schema_name
    except Exception as e:
        print(f"Error ensuring schema {schema_name}: {e}")
        raise
    finally:
        if conn:
            conn.close()

async def upsert_ingestion_record(db: AsyncSession, installation_id: int, schema_name: str, status: str) -> None:
    try:
        stmt = select(ShopifyIngestion).where(
            ShopifyIngestion.installation_id == installation_id
        ).order_by(ShopifyIngestion.updated_at.desc())
        result = await db.execute(stmt)
        existing = result.scalars().first()
        if existing:
            existing.schema_name = schema_name
            existing.status = status
            existing.updated_at = datetime.now()
        else:
            db.add(ShopifyIngestion(
                installation_id=installation_id,
                schema_name=schema_name,
                status=status
            ))
        await db.commit()
    except Exception as e:
        print(f"Failed to upsert ingestion record: {e}")
        await db.rollback()
        raise

# Endpoint: Start Shopify OAuth
@router.get("/auth")
async def shopify_auth(
    shop: str = Query(..., description="Shop domain (e.g. my-shop.myshopify.com)"),
    redirect_uri: Optional[str] = Query(None, description="Frontend callback URI"),
    state: str = Query(..., description="Opaque state from FE")
):
    """
    Endpoint: Start Shopify OAuth
    Constructs proper authorization URL with all required parameters
    """
    # Validate shop domain
    if not is_valid_shop_domain(shop):
        raise HTTPException(status_code=400, detail="Invalid shop domain")
    
    # Check Shopify configuration
    shopify_config = _shopify_runtime_config()
    if not shopify_config["api_key"] or not shopify_config["scopes"]:
        raise HTTPException(status_code=500, detail="Shopify not configured")
    
    # Use provided redirect_uri or default to backend callback
    effective_redirect = redirect_uri or "http://localhost:30036/shopify/callback"
    
    # Build complete authorization URL with ALL required parameters
    install_url = (
        f"https://{shop}/admin/oauth/authorize?"
        f"client_id={shopify_config['api_key']}"
        f"&scope={urllib.parse.quote(shopify_config['scopes'])}"
        f"&redirect_uri={urllib.parse.quote(effective_redirect)}" 
        f"&state={urllib.parse.quote(state)}"
    )
    
    # Debug logging 
    print(f"DEBUG: Generated OAuth URL length: {len(install_url)} chars")
    print(f"DEBUG: redirect_uri being used: {effective_redirect}")
    print(f"DEBUG: Full OAuth URL: {install_url}")
    
    return RedirectResponse(url=install_url, status_code=302)

@router.post("/details-stream")
async def shopify_details_stream(
    payload: dict,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db)
):
    """
    Handle Shopify OAuth callback with real-time streaming progress.
    Streams progress updates as Server-Sent Events (SSE).
    """
    async def event_generator():
        step_counter = 0
        
        try:
            step_counter += 1
            yield f"data: {json.dumps({'step': step_counter, 'message': 'Starting Shopify connection setup...', 'is_final': False})}\\n\\n"
            
            # STEP 1: Extract and validate parameters
            step_counter += 1
            yield f"data: {json.dumps({'step': step_counter, 'message': 'Validating OAuth parameters...', 'is_final': False})}\\n\\n"
            
            code = payload.get("code")
            shop = payload.get("shop")
            hmac_param = payload.get("hmac")
            state = payload.get("state")
            
            if not all([code, shop, hmac_param]):
                error_payload = {'step': step_counter, 'message': 'Missing required parameters', 'is_final': True, 'status': 'error'}
                yield f"data: {json.dumps(error_payload)}\\n\\n"
                return
            
            # STEP 2: Validate HMAC
            step_counter += 1
            yield f"data: {json.dumps({'step': step_counter, 'message': 'Verifying security signature...', 'is_final': False})}\\n\\n"
            
            params_without_hmac = {k: v for k, v in payload.items() if k != "hmac"}
            sorted_params = "&".join(f"{k}={v}" for k, v in sorted(params_without_hmac.items()))
            shopify_config = _shopify_runtime_config()
            calculated_hmac = hmac.new(
                shopify_config["api_secret"].encode('utf-8'),
                sorted_params.encode('utf-8'),
                hashlib.sha256
            ).hexdigest()
            
            if calculated_hmac != hmac_param:
                error_payload = {'step': step_counter, 'message': 'Security validation failed', 'is_final': True, 'status': 'error'}
                yield f"data: {json.dumps(error_payload)}\\n\\n"
                return
            
            # STEP 3: Check for existing installation
            step_counter += 1
            yield f"data: {json.dumps({'step': step_counter, 'message': 'Checking existing installations...', 'is_final': False})}\\n\\n"
            
            stmt = select(ShopifyInstallation).where(
                ShopifyInstallation.user_id == current_user.id,
                ShopifyInstallation.shop == shop
            )
            result = await db.execute(stmt)
            existing_installation = result.scalar_one_or_none()
            
            # STEP 4: Exchange OAuth code for access token
            step_counter += 1
            yield f"data: {json.dumps({'step': step_counter, 'message': 'Exchanging authorization code for access token...', 'is_final': False})}\\n\\n"
            
            access_token = None
            scope = _shopify_runtime_config()["scopes"]
            
            token_url = f"https://{shop}/admin/oauth/access_token"
            token_data = {
                "client_id": _shopify_runtime_config()["api_key"],
                "client_secret": _shopify_runtime_config()["api_secret"],
                "code": code
            }
            
            try:
                async with httpx.AsyncClient(timeout=20.0) as client:
                    token_resp = await client.post(token_url, json=token_data)
                    
                    if token_resp.status_code != 200:
                        code_already_used = "code was not found or was already used" in token_resp.text.lower()
                        
                        if code_already_used and existing_installation and existing_installation.access_token:
                            access_token = existing_installation.access_token
                            scope = existing_installation.scope or _shopify_runtime_config()["scopes"]
                            
                            step_counter += 1
                            yield f"data: {json.dumps({'step': step_counter, 'message': 'Using existing access token...', 'is_final': False})}\\n\\n"
                        else:
                            error_payload = {'step': step_counter, 'message': f'Token exchange failed: {token_resp.text[:200]}', 'is_final': True, 'status': 'error'}
                            yield f"data: {json.dumps(error_payload)}\\n\\n"
                            return
                    else:
                        token_response = token_resp.json()
                        access_token = token_response.get("access_token")
                        scope = token_response.get("scope", _shopify_runtime_config()["scopes"])
                        
            except httpx.HTTPError as e:
                if existing_installation and existing_installation.access_token:
                    access_token = existing_installation.access_token
                    scope = existing_installation.scope or _shopify_runtime_config()["scopes"]
                    
                    step_counter += 1
                    yield f"data: {json.dumps({'step': step_counter, 'message': 'Network error, using existing token...', 'is_final': False})}\\n\\n"
                else:
                    error_payload = {'step': step_counter, 'message': f'Token exchange network error: {str(e)}', 'is_final': True, 'status': 'error'}
                    yield f"data: {json.dumps(error_payload)}\\n\\n"
                    return
            
            if not access_token:
                error_payload = {'step': step_counter, 'message': 'No access token available', 'is_final': True, 'status': 'error'}
                yield f"data: {json.dumps(error_payload)}\\n\\n"
                return 
            
            # STEP 5: Generate schema name
            step_counter += 1
            yield f"data: {json.dumps({'step': step_counter, 'message': 'Generating database schema...', 'is_final': False})}\\n\\n"
            
            shop_slug = shop.replace(".myshopify.com", "").replace("-", "_")
            schema_name = shop_slug
            
            # STEP 6: Save installation to database
            step_counter += 1
            yield f"data: {json.dumps({'step': step_counter, 'message': 'Saving installation details...', 'is_final': False})}\\n\\n"
            
            if existing_installation:
                existing_installation.access_token = access_token
                existing_installation.scope = scope
                existing_installation.installed_at = datetime.now()
                installation = existing_installation
            else:
                installation = ShopifyInstallation(
                    user_id=current_user.id,
                    shop=shop,
                    access_token=access_token,
                    scope=scope,
                    installed_at=datetime.now()
                )
                db.add(installation)
            
            await db.commit()
            await db.refresh(installation)
            
            # STEP 7: Airbyte provisioning (if enabled)
            connection_id = None
            
            if _airbyte_runtime_config()["enabled_shopify"]:
                try:
                    # Step 7a: Create Shopify source (always create new, don't use database stored values)
                    step_counter += 1
                    yield f"data: {json.dumps({'step': step_counter, 'message': 'Creating Shopify data source in Airbyte...', 'is_final': False})}\\n\\n"
                    
                    source_id = await create_or_get_shopify_source(
                        installation.shop, 
                        installation.access_token
                        # Note: Not passing db and installation_id to force new creation
                    )
                    
                    # Step 7b: Get or create Postgres destination (always create new, don't use database stored values)
                    step_counter += 1
                    yield f"data: {json.dumps({'step': step_counter, 'message': 'Setting up PostgreSQL destination...', 'is_final': False})}\\n\\n"
                    
                    destination_id = await get_or_create_postgres_destination(schema_name=schema_name,shop_name=installation.shop)
                    # Note: Not passing db and installation_id to force new creation
                    
                    # Step 7c: Create connection (always create new, don't use database stored values)
                    step_counter += 1
                    yield f"data: {json.dumps({'step': step_counter, 'message': 'Creating data pipeline connection...', 'is_final': False})}\\n\\n"
                    
                    connection_id = await create_or_get_connection(
                        source_id, 
                        destination_id, 
                        schema_name
                        # Note: Not passing db and installation_id to force new creation
                    )
                    
                    step_counter += 1
                    yield f"data: {json.dumps({'step': step_counter, 'message': 'Airbyte connection created successfully!', 'is_final': False})}\\n\\n"
                    
                    # Update ShopifyIngestion record
                    step_counter += 1
                    yield f"data: {json.dumps({'step': step_counter, 'message': 'Updating ingestion records...', 'is_final': False})}\\n\\n"
                    
                    stmt = select(ShopifyIngestion).where(
                        ShopifyIngestion.installation_id == installation.id
                    ).order_by(ShopifyIngestion.updated_at.desc())
                    result = await db.execute(stmt)
                    ingestion = result.scalars().first()
                    
                    if ingestion:
                        ingestion.airbyte_source_id = source_id
                        ingestion.airbyte_destination_id = destination_id
                        ingestion.airbyte_connection_id = connection_id
                        ingestion.status = "ready"
                        ingestion.updated_at = datetime.now()
                    else:
                        ingestion = ShopifyIngestion(
                            installation_id=installation.id,
                            schema_name=schema_name,
                            airbyte_source_id=source_id,
                            airbyte_destination_id=destination_id,
                            airbyte_connection_id=connection_id,
                            status="ready",
                            created_at=datetime.now(),
                            updated_at=datetime.now()
                        )
                        db.add(ingestion)
                    
                    await db.commit()
                    
                except Exception as e:
                    import traceback
                    error_message = f"Airbyte setup failed: {str(e)}"
                    print(f"ERROR in Airbyte provisioning: {error_message}")
                    print(traceback.format_exc())
                    
                    error_payload = {
                        'step': step_counter, 
                        'message': error_message, 
                        'is_final': True, 
                        'status': 'error',
                        'error_details': str(e)
                    }
                    yield f"data: {json.dumps(error_payload)}\\n\\n"
                    return
            else:
                step_counter += 1
                yield f"data: {json.dumps({'step': step_counter, 'message': 'Airbyte integration disabled, skipping...', 'is_final': False})}\\n\\n"
            
            # STEP 8: Ensure connection entry exists for this user
            step_counter += 1
            yield f"data: {json.dumps({'step': step_counter, 'message': 'Registering Shopify connection...', 'is_final': False})}\\n\\n"

            application_connection = await create_shopify_connection_entry(
                user_id=current_user.id,
                shop=shop,
                schema_name=schema_name,
                db=db
            )
            destination_reachable = await verify_shopify_connection_entry(
                application_connection,
                db,
            )
            await db.refresh(application_connection)

            # STEP 9: Final success response
            step_counter += 1
            final_payload = {
                'step': step_counter,
                'message': 'Shopify connection completed successfully!',
                'is_final': True,
                'status': 'success',
                'data': {
                    'success': True,
                    'shop': shop,
                    'scope': scope,
                    'schema_name': schema_name,
                    # ``connections.id`` is the identifier accepted by the KB,
                    # schema, and governed query APIs.  Airbyte uses a distinct
                    # opaque UUID, which must not be presented as this value.
                    'connection_id': application_connection.id,
                    'connection_ready': destination_reachable,
                    'airbyte_connection_id': connection_id,
                    # The sync endpoints accept an installation or ingestion id.
                    'sync_target_id': installation.id,
                    'installation_id': installation.id,
                }
            }
            yield f"data: {json.dumps(final_payload)}\\n\\n"
            
        except Exception as e:
            import traceback
            error_message = f"Unexpected error: {str(e)}"
            print(f"ERROR in shopify-details-stream: {error_message}")
            print(traceback.format_exc())
            
            error_payload = {
                'step': step_counter + 1,
                'message': error_message,
                'is_final': True,
                'status': 'error',
                'error_details': traceback.format_exc()
            }
            yield f"data: {json.dumps(error_payload)}\\n\\n"
    
    return StreamingResponse(event_generator(), media_type="text/event-stream", headers={"X-Accel-Buffering": "no", "Cache-Control": "no-cache", "Connection": "keep-alive"})

@router.get("/ingestions", response_model=list[ShopifyIngestionPublic])
async def get_shopify_ingestions(
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db)
):
    stmt = (
        select(ShopifyIngestion, ShopifyInstallation.shop)
        .join(ShopifyInstallation, ShopifyIngestion.installation_id == ShopifyInstallation.id)
        .where(ShopifyInstallation.user_id == current_user.id)
    )
    result = await db.execute(stmt)
    rows = result.all()
    out: list[ShopifyIngestionPublic] = []
    for ing, shop in rows:
        out.append(ShopifyIngestionPublic(
            installation_id=ing.installation_id,
            shop=shop,
            schema_name=ing.schema_name,
            status=ing.status,
            last_sync_at=ing.last_sync_at
        ))
    return out

@router.get("/installations/{installation_id}/info")
async def get_shopify_installation_info(
    installation_id: int,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db)
):
    """
    Get Shopify installation information including shop name and schema.
    Useful for building dynamic destination configurations.
    """
    stmt = (
        select(ShopifyInstallation, ShopifyIngestion.schema_name)
        .join(ShopifyIngestion, ShopifyIngestion.installation_id == ShopifyInstallation.id)
        .where(
            ShopifyInstallation.id == installation_id,
            ShopifyInstallation.user_id == current_user.id
        )
    )
    result = await db.execute(stmt)
    row = result.first()
    
    if not row:
        raise HTTPException(status_code=404, detail="Shopify installation not found")
    
    installation, schema_name = row
    
    return {
        "installation_id": installation.id,
        "shop": installation.shop,
        "shop_slug": installation.shop.replace(".myshopify.com", "").replace("-", "_"),
        "schema_name": schema_name,
        "scope": installation.scope,
        "installed_at": installation.installed_at,
        "postgres_config": {
            "host": PG_HOST,
            "port": PG_PORT,
            "database": PG_DATABASE,
            "schema": schema_name,
            "raw_data_schema": schema_name
        }
    }


# -----------------------------
# Backfill: Ensure Shopify connections exist for existing installations
# -----------------------------
@router.post("/backfill-connections")
async def backfill_shopify_connections(
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db)
):
    """Create or update Connection rows (with schema_name) for all of the current user's Shopify installations.

    Useful if installations existed before the connection-creation logic was added.
    """
    print(f"[DEBUG] Backfill Shopify connections started for user_id={current_user.id}")

    # Fetch all installations for the user, with their ingestion schema
    stmt = (
        select(ShopifyInstallation.id, ShopifyInstallation.shop, ShopifyIngestion.schema_name)
        .join(ShopifyIngestion, ShopifyIngestion.installation_id == ShopifyInstallation.id)
        .where(ShopifyInstallation.user_id == current_user.id)
    )
    result = await db.execute(stmt)
    rows = result.all()

    created_or_updated: list[dict] = []

    for inst_id, shop, schema_name in rows:
        try:
            if not schema_name:
                # Ensure schema exists if missing
                schema_name = await ensure_postgres_schema_for_shop(shop)
                await upsert_ingestion_record(db, inst_id, schema_name, status="initializing")

            connection_name = f"Shopify - {shop}"
            print(f"[DEBUG] Backfill: ensuring connection for shop={shop} schema_name={schema_name}")

            # Find existing connection for this user+name
            stmt_conn = select(Connection).where(
                Connection.user_id == current_user.id,
                Connection.connection_name == connection_name
            )
            res_conn = await db.execute(stmt_conn)
            existing_conn: Optional[Connection] = res_conn.scalar_one_or_none()

            if existing_conn:
                existing_conn.host = PG_HOST
                existing_conn.port = PG_PORT
                existing_conn.database = PG_DATABASE
                existing_conn.username = PG_USER
                existing_conn.encrypted_password = encrypt_password(PG_PASSWORD)
                existing_conn.schema_name = schema_name
                existing_conn.type = "postgresql"
                existing_conn.isConnected = 0
                conn_obj = existing_conn
                action = "updated"
            else:
                conn_obj = Connection(
                    type="postgresql",
                    connection_name=connection_name,
                    host=PG_HOST,
                    port=PG_PORT,
                    database=PG_DATABASE,
                    username=PG_USER,
                    encrypted_password=encrypt_password(PG_PASSWORD),
                    user_id=current_user.id,
                    schema_name=schema_name,
                    isConnected=0
                )
                db.add(conn_obj)
                action = "created"

            await db.commit()
            await db.refresh(conn_obj)

            # Try to establish pool (best-effort)
            try:
                details = {
                    "type": "postgresql",
                    "host": PG_HOST,
                    "port": PG_PORT,
                    "database": PG_DATABASE,
                    "username": PG_USER,
                    "encrypted_password": encrypt_password(PG_PASSWORD)
                }
                established = await connection_pool.establish_connection(conn_obj.id, details)
                if established:
                    conn_obj.isConnected = 1
                    await db.commit()
            except Exception as e:
                print(f"[DEBUG] Backfill: pool establish failed for connection_id={conn_obj.id}: {e}")

            created_or_updated.append({
                "connection_id": conn_obj.id,
                "connection_name": conn_obj.connection_name,
                "schema_name": conn_obj.schema_name,
                "action": action
            })
        except Exception as e:
            print(f"[DEBUG] Backfill error for shop={shop}: {e}")

    print(f"[DEBUG] Backfill Shopify connections finished for user_id={current_user.id}. changed={len(created_or_updated)}")
    return {"changed": created_or_updated}

# Response models for Shopify tables
# Get all Shopify tables for a user
@router.get("/tables", response_model=list[ShopifyTableResponse])
async def get_all_shopify_tables(
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db)
):
    """Get all tables from all Shopify installations for the current user."""
    # Get all installations with their ingestions
    stmt = (
        select(ShopifyIngestion, ShopifyInstallation.shop, ShopifyInstallation.id)
        .join(ShopifyInstallation, ShopifyIngestion.installation_id == ShopifyInstallation.id)
        .where(ShopifyInstallation.user_id == current_user.id)
    )
    result = await db.execute(stmt)
    rows = result.all()
    
    responses = []
    for ing, shop, installation_id in rows:
        # Get tables for this schema
        tables = await asyncio.to_thread(get_postgres_tables_by_schema, ing.schema_name)
        responses.append(ShopifyTableResponse(
            installation_id=installation_id,
            shop=shop,
            schema_name=ing.schema_name,
            tables=tables,
            total_tables=len(tables)
        ))
    
    return responses

# Get tables for a specific Shopify installation
@router.get("/installations/{installation_id}/tables", response_model=ShopifyTableResponse)
async def get_shopify_installation_tables(
    installation_id: int,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db)
):
    """Get all tables for a specific Shopify installation."""
    # Verify installation belongs to user
    stmt = (
        select(ShopifyIngestion, ShopifyInstallation.shop, ShopifyInstallation.id)
        .join(ShopifyInstallation, ShopifyIngestion.installation_id == ShopifyInstallation.id)
        .where(
            ShopifyInstallation.id == installation_id,
            ShopifyInstallation.user_id == current_user.id
        )
    )
    result = await db.execute(stmt)
    row = result.first()
    
    if not row:
        raise HTTPException(status_code=404, detail="Shopify installation not found")
    
    ing, shop, inst_id = row
    
    # Get tables for this schema
    tables = await asyncio.to_thread(get_postgres_tables_by_schema, ing.schema_name)
    
    return ShopifyTableResponse(
        installation_id=inst_id,
        shop=shop,
        schema_name=ing.schema_name,
        tables=tables,
        total_tables=len(tables)
    )

# Get table details (columns) for a Shopify table
@router.get("/installations/{installation_id}/tables/{table_name}/columns", response_model=ShopifyTableDetailResponse)
async def get_shopify_table_columns(
    installation_id: int,
    table_name: str,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db)
):
    """Get column information for a specific table in a Shopify installation."""
    # Verify installation belongs to user and get schema
    stmt = (
        select(ShopifyIngestion.schema_name, ShopifyInstallation.shop)
        .join(ShopifyInstallation, ShopifyIngestion.installation_id == ShopifyInstallation.id)
        .where(
            ShopifyInstallation.id == installation_id,
            ShopifyInstallation.user_id == current_user.id
        )
    )
    result = await db.execute(stmt)
    row = result.first()
    
    if not row:
        raise HTTPException(status_code=404, detail="Shopify installation not found")
    
    schema_name, shop = row
    
    # Get column information from PostgreSQL
    try:
        def get_table_columns():
            conn = get_pg_connection()
            conn.autocommit = True
            with conn.cursor() as cur:
                cur.execute("""
                    SELECT 
                        column_name,
                        data_type,
                        character_maximum_length,
                        is_nullable,
                        column_default
                    FROM information_schema.columns
                    WHERE table_schema = %s AND table_name = %s
                    ORDER BY ordinal_position
                """, (schema_name, table_name))
                columns = [
                    {
                        "name": row[0],
                        "type": row[1],
                        "max_length": row[2],
                        "nullable": row[3] == "YES",
                        "default": row[4]
                    }
                    for row in cur.fetchall()
                ]
            conn.close()
            return columns
        columns = await asyncio.to_thread(get_table_columns)
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Failed to get table columns: {str(e)}")
    
    if not columns:
        raise HTTPException(status_code=404, detail=f"Table '{table_name}' not found in schema '{schema_name}'")
    
    return ShopifyTableDetailResponse(
        shop=shop,
        schema_name=schema_name,
        table_name=table_name,
        columns=columns
    )

# Get sample data from a Shopify table
@router.get("/installations/{installation_id}/tables/{table_name}/sample", response_model=ShopifyTableSampleResponse)
async def get_shopify_table_sample(
    installation_id: int,
    table_name: str,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
    page: int = Query(1, ge=1, description="Page number"),
    limit: int = Query(15, ge=1, le=100, description="Number of rows per page")
):
    """Get sample data from a specific table in a Shopify installation."""
    # Verify installation belongs to user and get schema
    stmt = (
        select(ShopifyIngestion.schema_name, ShopifyInstallation.shop)
        .join(ShopifyInstallation, ShopifyIngestion.installation_id == ShopifyInstallation.id)
        .where(
            ShopifyInstallation.id == installation_id,
            ShopifyInstallation.user_id == current_user.id
        )
    )
    result = await db.execute(stmt)
    row = result.first()
    
    if not row:
        raise HTTPException(status_code=404, detail="Shopify installation not found")
    
    schema_name, shop = row
    
    # Get sample data from PostgreSQL
    try:
        def get_sample_data():
            conn = get_pg_connection()
            conn.autocommit = True
            offset = (page - 1) * limit
            with conn.cursor(cursor_factory=RealDictCursor) as cur:
                # Get total count
                cur.execute(f'SELECT COUNT(*) FROM "{schema_name}"."{table_name}"')
                total_rows = cur.fetchone()['count']
                
                # Get paginated data
                cur.execute(f'SELECT * FROM "{schema_name}"."{table_name}" LIMIT %s OFFSET %s', (limit, offset))
                rows = cur.fetchall()
                # Convert to list of dicts
                data = [dict(row) for row in rows]
            conn.close()
            return data, total_rows
        data, total_rows = await asyncio.to_thread(get_sample_data)
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Failed to get sample data: {str(e)}")
    
    # Convert data for JSON serialization
    data = convert_decimals_for_json(data)
    
    return ShopifyTableSampleResponse(
        shop=shop,
        schema_name=schema_name,
        table_name=table_name,
        data=data,
        total_rows=total_rows,
        page=page,
        limit=limit
    )

# Get schema name for AI/analytics use
@router.get("/schema")
async def get_shopify_schema(
    shop: Optional[str] = Query(None, description="Optional shop domain to get specific schema"),
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db)
):
    """
    Get the schema name for the current user's Shopify installation.
    This endpoint is useful for AI models to determine which schema to query for analytics.
    """
    schema_name = await get_shopify_schema_for_user(current_user.id, shop, db)
    
    if not schema_name:
        raise HTTPException(
            status_code=404,
            detail=f"No active Shopify installation found for user{f' and shop {shop}' if shop else ''}"
        )
    
    return {
        "schema_name": schema_name,
        "shop": shop,
        "user_id": current_user.id
    }


# -----------------------------------------------------------------------------
# Chunk 4: Data Sync & Transformation (dbt & Airbyte Triggers)
# -----------------------------------------------------------------------------

async def trigger_dbt_run(schema_name: str) -> None:
    """
    Trigger a dbt run after a successful Airbyte sync.

    Payload example:
    {
        "source_db": "<PG_USER>",
        "source_schema": "<schema_name>",
        "dest_schema": "<schema_name>"
    }
    """
    dbt_run_url = get_dbt_run_url()
    if not dbt_run_url:
        print("DBT_RUN_URL is not configured; skipping dbt trigger.")
        return

    if not schema_name:
        print("schema_name is empty; skipping dbt trigger.")
        return

    payload = {
        "source_db": DBT_SOURCE_DB,
        "source_schema": schema_name,
        "dest_schema": schema_name,
    }

    try:
        async with httpx.AsyncClient(timeout=60.0) as client:
            resp = await client.post(dbt_run_url, json=payload)
            resp.raise_for_status()
            print(f"✓ Triggered dbt for schema '{schema_name}'. Status={resp.status_code}")
    except Exception as e:
        # We don't want dbt failures to break API responses, so just log.
        print(f"⚠️  Failed to trigger dbt for schema '{schema_name}': {e}")


@router.get("/airbyte/check", response_model=AirbyteCheckResponse)
async def airbyte_check(current_user: User = Depends(get_current_user)):
    """
    Check Airbyte configuration status.
    """
    airbyte_config = _airbyte_runtime_config()
    configured = bool(
        airbyte_config["url"] and airbyte_config["workspace_id"] and airbyte_config["enabled_shopify"]
    )
    result = AirbyteCheckResponse(
        configured=configured,
        style=airbyte_config["api_style"],
        base_url=airbyte_config["url"],
        has_api_key=bool(airbyte_config["api_key"]),
        has_basic_auth=bool(
            airbyte_config["username"] and airbyte_config["password"] and not airbyte_config["api_key"]
        ),
        workspace_id_present=bool(airbyte_config["workspace_id"])
    )
    if not configured:
        result.error = "Missing required Airbyte envs"
        return result
    try:
        # simple call that needs only workspaceId
        await _airbyte_post("source_definitions/list", {"workspaceId": airbyte_config["workspace_id"]})
        result.sources_list_ok = True
    except HTTPException as he:
        result.error = he.detail if isinstance(he.detail, str) else str(he.detail)
    except Exception as e:
        result.error = str(e)
    return result


@router.post("/airbyte/sync/{connection_id}")
async def trigger_airbyte_sync(
    connection_id: str,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db)
):
    """
    Manually trigger an Airbyte sync for a specific connection.
    Also checks status and conditionally triggers dbt if successful.
    """
    
    try:
        # Fetch ingestion record - try as installation_id first
        stmt = (
            select(ShopifyIngestion)
            .join(ShopifyInstallation, ShopifyIngestion.installation_id == ShopifyInstallation.id)
            .where(
                ShopifyInstallation.id == int(connection_id),
                ShopifyInstallation.user_id == current_user.id
            )
            .order_by(ShopifyIngestion.updated_at.desc())
        )
        result = await db.execute(stmt)
        ingestion = result.scalars().first()
        
        # If not found, try as ingestion_id
        if not ingestion:
            stmt = (
                select(ShopifyIngestion)
                .join(ShopifyInstallation, ShopifyIngestion.installation_id == ShopifyInstallation.id)
                .where(
                    ShopifyIngestion.id == int(connection_id),
                    ShopifyInstallation.user_id == current_user.id
                )
            )
            result = await db.execute(stmt)
            ingestion = result.scalars().first()
        
        if not ingestion:
            raise HTTPException(
                status_code=404,
                detail="Installation or ingestion not found for current user"
            )
        
        if not ingestion.airbyte_connection_id:
            raise HTTPException(
                status_code=404,
                detail="Airbyte connection not provisioned for this installation"
            )

        print(f"Triggering sync for connection {ingestion.airbyte_connection_id} (Installation {ingestion.installation_id})")
        
        # Trigger Sync
        try:
            job_resp = await airbyte_request("POST", "/jobs", {
                "jobType": "sync",
                "connectionId": ingestion.airbyte_connection_id
            })
            job = job_resp.get("job")
            # In some Airbyte versions it returns just the job object, in others wrapped in "job"
            if not job and "status" in job_resp:
                job = job_resp
                
            job_id = job.get("id") if job else None
            
            if job_id:
                ingestion.airbyte_last_job_id = job_id
                ingestion.status = "syncing"
                ingestion.updated_at = datetime.now()
                await db.commit()
                
            return {
                "success": True, 
                "job_id": job_id,
                "message": "Sync triggered successfully"
            }
            
        except Exception as e:
            raise HTTPException(
                status_code=502, 
                detail=f"Failed to trigger Airbyte sync: {str(e)}"
            )

    except ValueError:
        raise HTTPException(
            status_code=400,
            detail="Invalid connection_id format. Must be a numeric ID."
        )
    except HTTPException:
        raise


@router.get("/installations", response_model=list[ShopifyInstallationPublic])
async def get_shopify_installations(
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db)
):
    stmt = select(ShopifyInstallation).where(ShopifyInstallation.user_id == current_user.id)
    result = await db.execute(stmt)
    installations = result.scalars().all()
    return [ShopifyInstallationPublic.model_validate(inst) for inst in installations]


@router.get("/airbyte/sync/{job_id}/status")
async def get_sync_status(
    job_id: str,
    current_user: User = Depends(get_current_user)
):
    """
    Check status of an Airbyte sync job.
    """
    try:
        response = await airbyte_request("GET", f"/jobs/{job_id}")
        
        return {
            "success": True,
            "job_id": job_id,
            "status": response.get("status"),
            "created_at": response.get("createdAt"),
            "updated_at": response.get("updatedAt"),
            "records_synced": response.get("recordsSynced", 0)
        }
        
    except Exception as e:
        raise HTTPException(
            status_code=502,
            detail=f"Failed to get sync status: {str(e)}"
        )


@router.get("/airbyte/sync/{connection_id}/latest-status")
async def get_latest_sync_status(
    connection_id: str,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db)
):
    """
    Fetch the latest Airbyte sync job status for a connection using the stored job ID.
    """
    if not _airbyte_runtime_config()["enabled_shopify"]:
        raise HTTPException(
            status_code=400,
            detail="Airbyte integration is disabled"
        )
    
    try:
        # Fetch ingestion record - try as installation_id first
        stmt = (
            select(ShopifyIngestion)
            .join(ShopifyInstallation, ShopifyIngestion.installation_id == ShopifyInstallation.id)
            .where(
                ShopifyInstallation.id == int(connection_id),
                ShopifyInstallation.user_id == current_user.id
            )
            .order_by(ShopifyIngestion.updated_at.desc())
        )
        result = await db.execute(stmt)
        ingestion = result.scalars().first()
        
        # If not found, try as ingestion_id
        if not ingestion:
            stmt = (
                select(ShopifyIngestion)
                .join(ShopifyInstallation, ShopifyIngestion.installation_id == ShopifyInstallation.id)
                .where(
                    ShopifyIngestion.id == int(connection_id),
                    ShopifyInstallation.user_id == current_user.id
                )
            )
            result = await db.execute(stmt)
            ingestion = result.scalars().first()
        
        if not ingestion:
            raise HTTPException(
                status_code=404,
                detail="Installation or ingestion not found for current user"
            )
        
        if not ingestion.airbyte_last_job_id:
            raise HTTPException(
                status_code=404,
                detail="No sync job has been triggered for this connection"
            )
        
        try:
            job_id = ingestion.airbyte_last_job_id
            response = await airbyte_request("GET", f"/jobs/{job_id}")

            status = response.get("status")

            should_trigger_dbt = (
                status in ("succeeded", "success", "completed")
                and ingestion.schema_name
                and ingestion.last_dbt_job_id != job_id
            )

            if should_trigger_dbt:
                await trigger_dbt_run(ingestion.schema_name)
                ingestion.last_dbt_job_id = job_id
                ingestion.updated_at = datetime.now()
                try:
                    await db.commit()
                except Exception as db_err:
                    await db.rollback()
                    print(f"⚠️  Failed to persist last_dbt_job_id for ingestion {ingestion.id}: {db_err}")

            return {
                "success": True,
                "connection_id": ingestion.airbyte_connection_id,
                "job_id": job_id,
                "status": status,
                "created_at": response.get("createdAt"),
                "updated_at": response.get("updatedAt"),
                "records_synced": response.get("recordsSynced", 0)
            }
        
        except Exception as e:
            raise HTTPException(
                status_code=502,
                detail=f"Failed to get sync status: {str(e)}"
            )
    
    except ValueError:
        raise HTTPException(
            status_code=400,
            detail="Invalid connection_id format. Must be a numeric ID."
        )
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(
            status_code=502,
            detail=f"Failed to get sync status: {str(e)}"
        )
