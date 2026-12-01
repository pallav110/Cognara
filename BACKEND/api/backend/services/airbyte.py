"""
Airbyte API Integration Service

Handles all communication with Airbyte API for Shopify data synchronization:
- Token management and authentication
- Source, destination, and connection CRUD operations
- Sync triggering and provisioning
"""
import asyncio
import base64
import json
import re
import time
from typing import Optional, Dict, Any

import httpx
from fastapi import HTTPException

from config.settings import (
    PG_HOST,
    PG_PORT,
    PG_DATABASE,
    PG_USER,
    PG_PASSWORD,
)
from services.runtime_settings import (
    get_airbyte_runtime_config,
    get_shopify_runtime_config,
)

# Type imports for database session (only used for type hints)
from typing import TYPE_CHECKING
if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession


# =============================================================================
# Token Cache (global)
# =============================================================================
_airbyte_token_cache: Dict[str, Any] = {"token": None, "expires_at": 0}


# =============================================================================
# Core API Helpers
# =============================================================================

def _airbyte_config() -> Dict[str, Any]:
    return get_airbyte_runtime_config()


def _shopify_config() -> Dict[str, Any]:
    return get_shopify_runtime_config()

def _airbyte_headers() -> dict:
    """Get common headers for Airbyte API requests."""
    airbyte_config = _airbyte_config()
    headers = {"Content-Type": "application/json"}
    if airbyte_config["api_key"]:
        headers["Authorization"] = f"Bearer {airbyte_config['api_key']}"
    # Airbyte Cloud often accepts workspace in header as well
    if airbyte_config["api_style"] == "cloud" and airbyte_config["workspace_id"]:
        headers["X-Airbyte-Workspace-Id"] = airbyte_config["workspace_id"]
    return headers


async def _airbyte_post(path: str, payload: dict) -> dict:
    """Make a POST request to Airbyte API (OSS-style)."""
    airbyte_config = _airbyte_config()
    if not airbyte_config["url"]:
        raise RuntimeError("AIRBYTE_URL is not configured")
    base = str(airbyte_config["url"]).rstrip("/")
    # If base already contains a /v1 segment, don't prepend another; else choose by style
    if re.search(r"/v1($|/)", base):
        url = f"{base}/{path.lstrip('/')}"
    else:
        prefix = "/api/v1" if airbyte_config["api_style"] == "oss" else "/v1"
        url = f"{base}{prefix}/{path.lstrip('/')}"
    auth = None
    if airbyte_config["username"] and airbyte_config["password"] and not airbyte_config["api_key"]:
        auth = (airbyte_config["username"], airbyte_config["password"])
    # Debug (non-sensitive)
    try:
        print(
            f"[Airbyte] POST {url} style={airbyte_config['api_style']} "
            f"has_api_key={bool(airbyte_config['api_key'])} basic_auth={bool(auth)} "
            f"workspace_id_set={bool(airbyte_config['workspace_id'])}"
        )
    except Exception:
        pass
    async with httpx.AsyncClient(timeout=30.0, auth=auth) as client:
        resp = await client.post(url, headers=_airbyte_headers(), json=payload)
        if resp.status_code >= 400:
            # Log details to server for debugging, but only return minimal to client
            try:
                print(f"[Airbyte] Error {resp.status_code} for {url}: {resp.text[:500]}")
            except Exception:
                pass
            raise HTTPException(status_code=502, detail=f"Airbyte error {resp.status_code}: {resp.text[:300]}")
        return resp.json()


async def _airbyte_get_definition_id(kind: str, name: str) -> Optional[str]:
    """Get source or destination definition ID by name."""
    path = "source_definitions/list" if kind == "source" else "destination_definitions/list"
    data = await _airbyte_post(path, {"workspaceId": _airbyte_config()["workspace_id"]})
    items_key = "sourceDefinitions" if kind == "source" else "destinationDefinitions"
    for item in data.get(items_key, []):
        if item.get("name", "").lower() == name.lower():
            return item.get(f"{kind}DefinitionId")
    return None


async def get_airbyte_token() -> str:
    """
    Get Airbyte access token using client credentials.
    Tokens expire in 900 seconds (15 minutes).
    """
    global _airbyte_token_cache
    airbyte_config = _airbyte_config()
    config_signature = (
        airbyte_config["api_url"],
        airbyte_config["client_id"],
        airbyte_config["client_secret"],
    )
    if _airbyte_token_cache.get("config_signature") != config_signature:
        _airbyte_token_cache = {"token": None, "expires_at": 0, "config_signature": config_signature}
    
    # Check if cached token is still valid
    if (_airbyte_token_cache["token"] and 
        time.time() < _airbyte_token_cache["expires_at"] - 60):  # 60s buffer
        return _airbyte_token_cache["token"]
    
    # Request new token
    token_url = f"{airbyte_config['api_url']}/applications/token"
    
    # Create Basic Auth header
    credentials = f"{airbyte_config['client_id']}:{airbyte_config['client_secret']}"
    encoded_credentials = base64.b64encode(credentials.encode()).decode()
    
    headers = {
        "Authorization": f"Basic {encoded_credentials}",
        "Content-Type": "application/json"
    }
    
    data = {
        "grant_type": "client_credentials",
        "client_id": airbyte_config["client_id"],
        "client_secret": airbyte_config["client_secret"]
    }
    
    print(f"\n{'='*80}")
    print(f"[AIRBYTE TOKEN REQUEST]")
    print(f"  URL: {token_url}")
    print(f"  Client ID: {airbyte_config['client_id']}")
    client_secret = airbyte_config["client_secret"]
    print(f"  Client Secret: {'*' * 10}...{client_secret[-4:] if client_secret else 'None'}")
    print(f"  Basic Auth (preview): Basic {encoded_credentials[:30]}...")
    print(f"{'='*80}\n")
    
    try:
        async with httpx.AsyncClient(timeout=20.0) as client:
            resp = await client.post(token_url, json=data, headers=headers)
            
            print(f"\n{'='*80}")
            print(f"[AIRBYTE TOKEN RESPONSE]")
            print(f"  Status: {resp.status_code}")
            print(f"  Response: {resp.text[:500]}")
            print(f"{'='*80}\n")
            
            if resp.status_code != 200:
                raise HTTPException(
                    status_code=502,
                    detail=f"Failed to get Airbyte token: {resp.status_code} - {resp.text}"
                )
            
            token_data = resp.json()
            access_token = token_data.get("access_token")
            expires_in = token_data.get("expires_in", 900)
            
            # Cache the token
            _airbyte_token_cache["token"] = access_token
            _airbyte_token_cache["expires_at"] = time.time() + expires_in
            
            token_preview = f"{access_token[:20]}...{access_token[-10:]}" if access_token and len(access_token) > 30 else access_token
            print(f"✓ Airbyte token obtained, expires in {expires_in}s")
            print(f"  Token preview: {token_preview}")
            return access_token
            
    except httpx.HTTPError as e:
        raise HTTPException(
            status_code=502,
            detail=f"Airbyte token request failed: {str(e)}"
        )


async def airbyte_request(method: str, endpoint: str, data: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """
    Make authenticated request to Airbyte API.
    
    Args:
        method: HTTP method (GET, POST, etc.)
        endpoint: API endpoint (e.g., /sources or /connections)
        data: Request payload for POST/PUT
    
    Returns:
        JSON response
    """
    token = await get_airbyte_token()
    
    # Normalize endpoint to ensure it starts with /
    if not endpoint.startswith("/"):
        endpoint = "/" + endpoint
    
    # Build URL - all endpoints use /v1 prefix
    if endpoint.startswith("/api/public") or endpoint.startswith("/v1"):
        url = f"https://api.airbyte.com{endpoint}"
    else:
        url = f"https://api.airbyte.com/v1{endpoint}"
    
    headers = {
        "Authorization": f"Bearer {token}",
        "Content-Type": "application/json"
    }
    
    # Logging
    token_preview = f"{token[:20]}...{token[-10:]}" if token and len(token) > 30 else token
    print("="*80)
    print("[AIRBYTE REQUEST]")
    print(f"Method: {method.upper()}")
    print(f"URL: {url}")
    print(f"Endpoint: {endpoint}")
    airbyte_config = _airbyte_config()
    print(f"Base URL (AIRBYTE_API_URL): {airbyte_config['api_url']}")
    print(f"Workspace ID: {airbyte_config['workspace_id']}")
    print(f"Token (preview): {token_preview}")
    print(f"Headers: {json.dumps({k: v[:50] + '...' if len(str(v)) > 50 else v for k, v in headers.items()}, indent=2)}")
    if data:
        print(f"Payload: {json.dumps(data, indent=2)}")
    print("="*80)
    
    try:
        async with httpx.AsyncClient(timeout=120.0) as client:
            if method.upper() == "GET":
                resp = await client.get(url, headers=headers)
            elif method.upper() == "POST":
                resp = await client.post(url, json=data, headers=headers)
            elif method.upper() == "PUT":
                resp = await client.put(url, json=data, headers=headers)
            elif method.upper() == "DELETE":
                resp = await client.delete(url, headers=headers)
            else:
                raise ValueError(f"Unsupported HTTP method: {method}")
        
        # Log response
        response_text = resp.text
        print("="*80)
        print("[AIRBYTE RESPONSE]")
        print(f"Status: {resp.status_code}")
        print(f"Response Headers: {dict(resp.headers)}")
        print(f"Response Body (first 1000 chars): {response_text[:1000]}")
        if len(response_text) > 1000:
            print(f"... (truncated, total length: {len(response_text)} chars)")
        print("="*80)
        
        if resp.status_code not in (200, 201):
            print(f"❌ [AIRBYTE ERROR] Status: {resp.status_code}")
            print(f"Full response: {response_text}")
            print(f"Request was: {method.upper()} {url}")
            if data:
                print(f"Payload was: {json.dumps(data, indent=2)}")
            raise HTTPException(status_code=502, detail=f"Airbyte API error: {resp.status_code} - {resp.text}")
        
        return resp.json()
        
    except httpx.HTTPError as e:
        print(f"❌ [AIRBYTE HTTP ERROR]")
        print(f"Request was: {method.upper()} {url}")
        print(f"\n{str(e)}")
        raise HTTPException(status_code=502, detail=f"Airbyte request failed: {str(e)}")


async def get_source_definition_id(source_name: str = "Shopify") -> str:
    """
    Get the source definition ID for Shopify.
    
    Returns:
        Source definition ID for Shopify
    """
    try:
        # List all source definitions
        response = await airbyte_request("GET", "/source_definitions")
        
        for definition in response.get("data", []):
            if definition.get("name", "").lower() == source_name.lower():
                source_def_id = definition["sourceDefinitionId"]
                print(f"✓ Found {source_name} source definition: {source_def_id}")
                return source_def_id
        
        raise HTTPException(
            status_code=404,
            detail=f"Source definition not found for: {source_name}"
        )
    except Exception as e:
        print(f"Error getting source definition: {e}")
        raise


async def get_destination_definition_id(destination_name: str = "Postgres") -> str:
    """
    Get the destination definition ID for PostgreSQL.
    
    Returns:
        Destination definition ID for Postgres
    """
    try:
        # List all destination definitions
        response = await airbyte_request("GET", "/destination_definitions")
        
        for definition in response.get("data", []):
            if definition.get("name", "").lower() == destination_name.lower():
                dest_def_id = definition["destinationDefinitionId"]
                print(f"✓ Found {destination_name} destination definition: {dest_def_id}")
                return dest_def_id
        
        raise HTTPException(
            status_code=404,
            detail=f"Destination definition not found for: {destination_name}"
        )
    except Exception as e:
        print(f"Error getting destination definition: {e}")
        raise


# =============================================================================
# Source & Destination CRUD
# =============================================================================

async def create_or_get_shopify_source(
    shop: str, 
    access_token: str, 
    db: "AsyncSession" = None, 
    installation_id: int = None
) -> str:
    """
    Create a new Shopify source in Airbyte, or retrieve from database if exists.
    
    Args:
        shop: Shopify shop domain (e.g., 'my-store.myshopify.com')
        access_token: Shopify access token
        db: Optional database session to check for existing source_id
        installation_id: Optional installation ID to look up in database
    
    Returns:
        Source ID
    """
    # Check database first if db and installation_id are provided
    if db and installation_id:
        try:
            from sqlalchemy import select
            from models import ShopifyIngestion
            
            stmt = select(ShopifyIngestion).where(
                ShopifyIngestion.installation_id == installation_id
            ).order_by(ShopifyIngestion.updated_at.desc())
            result = await db.execute(stmt)
            ingestion = result.scalars().first()
            
            if ingestion and ingestion.airbyte_source_id:
                print(f"✓ Retrieved source_id from database: {ingestion.airbyte_source_id}")
                return ingestion.airbyte_source_id
        except Exception as e:
            print(f"⚠️  Could not retrieve source_id from database: {e}, creating new source...")
    
    # Remove .myshopify.com from shop name for Airbyte
    shop_name = shop.replace(".myshopify.com", "")
    desired_name = f"Shopify - {shop}"
    
    print(f"\n{'='*80}")
    print(f"[SHOPIFY SOURCE] Creating new Shopify source")
    print(f"  Shop: {shop}")
    print(f"  Shop name (for Airbyte): {shop_name}")
    print(f"  Desired name: {desired_name}")
    print(f"  Shopify access token (preview): {access_token}...{access_token[-10:] if len(access_token) > 30 else ''}")
    print(f"{'='*80}\n")
    
    try:
        # Create new Shopify source - no need for sourceDefinitionId, use sourceType instead
        print(f"[SHOPIFY SOURCE] Preparing source configuration...")
        configuration = {
            "credentials": {
                "auth_method": "oauth2.0",
                "client_id": _shopify_config()["api_key"],
                "client_secret": _shopify_config()["api_secret"],
                "access_token": access_token
            },
            "sourceType": "shopify",
            "shop": shop_name
        }
        
        create_payload = {
            "configuration": configuration,
            "name": desired_name,
            "workspaceId": _airbyte_config()["workspace_id"]
        }
        
        print(f"[SHOPIFY SOURCE] Sending create request to Airbyte...")
        print(f"  Payload structure: configuration with sourceType='shopify'")
        create_resp = await airbyte_request("POST", "/sources", create_payload)
        
        source_id = create_resp["sourceId"]
        print(f"✓ Created Shopify source: {source_id}")
        return source_id
        
    except Exception as e:
        print(f"Error creating/getting Shopify source: {e}")
        raise


async def get_or_create_postgres_destination(
    schema_name: str, 
    shop_name: str = None,
    db: "AsyncSession" = None, 
    installation_id: int = None
) -> str:
    """
    Get or create PostgreSQL destination.
    
    If shop_name is provided, creates/gets a shop-specific destination.
    Otherwise, retrieves from database or env variable.
    
    Args:
        schema_name: Schema name for this destination
        shop_name: Optional Shopify shop name (e.g., 'my-store.myshopify.com')
        db: Optional database session to check for existing destination_id
        installation_id: Optional installation ID to look up in database
    
    Returns:
        Destination ID
    """
    # If shop_name is provided, create shop-specific destination
    if shop_name:
        try:
            # Use shop_name in the destination name for uniqueness
            desired_name = f"Postgres - {shop_name}"
            
            # Create new destination with shop-specific schema configuration
            configuration = {
                "host": PG_HOST,
                "port": PG_PORT,
                "database": PG_DATABASE,
                "username": PG_USER,
                "password": PG_PASSWORD,
                "schema": schema_name,              
                "ssl_mode": {
                    "mode": "require"
                },
                "tunnel_method": {
                    "tunnel_method": "NO_TUNNEL"
                },
                "destinationType": "postgres",
                "raw_data_schema": schema_name+"_raw"     
            }
            
            create_payload = {
                "configuration": configuration,
                "name": desired_name,
                "workspaceId": _airbyte_config()["workspace_id"]
            }
            
            print(f"Creating new Postgres destination for {shop_name} with schema '{schema_name}'")
            create_resp = await airbyte_request("POST", "destinations", create_payload)
            destination_id = create_resp["destinationId"]
            print(f"✓ Created Postgres destination: {destination_id}")
            
            return destination_id
            
        except Exception as e:
            print(f"Error creating/getting Postgres destination: {e}")
            raise
    
    # Otherwise, check database first if db and installation_id are provided
    if db and installation_id:
        try:
            from sqlalchemy import select
            from models import ShopifyIngestion
            
            stmt = select(ShopifyIngestion).where(
                ShopifyIngestion.installation_id == installation_id
            ).order_by(ShopifyIngestion.updated_at.desc())
            result = await db.execute(stmt)
            ingestion = result.scalars().first()
            
            if ingestion and ingestion.airbyte_destination_id:
                print(f"✓ Retrieved destination_id from database: {ingestion.airbyte_destination_id}")
                return ingestion.airbyte_destination_id
        except Exception as e:
            print(f"⚠️  Could not retrieve destination_id from database: {e}, using env variable...")
    
    # Fall back to env variable
    destination_id = _airbyte_config()["pg_destination_id"]
    if not destination_id:
        raise HTTPException(
            status_code=500,
            detail="AIRBYTE_PG_DESTINATION_ID is not configured"
        )
    
    print(f"✓ Using existing Postgres destination: {destination_id}")
    return destination_id


# =============================================================================
# Connection CRUD & Sync Helpers
# =============================================================================

async def _create_or_get_connection(source_id: str, destination_id: str, schema_name: str) -> str:
    """Create or get connection for OSS-style API."""
    conns = await _airbyte_post("connections/list", {"workspaceId": _airbyte_config()["workspace_id"]})
    for c in conns.get("connections", []):
        if c.get("sourceId") == source_id and c.get("destinationId") == destination_id:
            return c["connectionId"]
    create_payload = {
        "name": f"Shopify to Postgres - {schema_name}",
        "sourceId": source_id,
        "destinationId": destination_id,
        "namespaceDefinition": "customformat",
        "namespaceFormat": schema_name,
        "status": "active",
        "syncCatalog": {"streams": []},
        "scheduleType": "manual"
    }
    created = await _airbyte_post("connections/create", create_payload)
    return created["connectionId"]


async def _trigger_airbyte_sync(connection_id: str) -> None:
    """Trigger a sync for an Airbyte connection (OSS-style)."""
    await _airbyte_post("connections/sync", {"connectionId": connection_id})


async def create_or_get_connection(
    source_id: str, 
    destination_id: str, 
    schema_name: str, 
    db: "AsyncSession" = None, 
    installation_id: int = None
) -> str:
    """
    Create or retrieve Airbyte connection between source and destination, or from database.
    
    Args:
        source_id: Airbyte source ID
        destination_id: Airbyte destination ID
        schema_name: PostgreSQL schema name (used as prefix)
        db: Optional database session to check for existing connection_id
        installation_id: Optional installation ID to look up in database
    
    Returns:
        Connection ID
    """
    # Check database first if db and installation_id are provided
    if db and installation_id:
        try:
            from sqlalchemy import select
            from models import ShopifyIngestion
            
            stmt = select(ShopifyIngestion).where(
                ShopifyIngestion.installation_id == installation_id
            ).order_by(ShopifyIngestion.updated_at.desc())
            result = await db.execute(stmt)
            ingestion = result.scalars().first()
            
            if ingestion and ingestion.airbyte_connection_id:
                print(f"✓ Retrieved connection_id from database: {ingestion.airbyte_connection_id}")
                return ingestion.airbyte_connection_id
        except Exception as e:
            print(f"⚠️  Could not retrieve connection_id from database: {e}, checking Airbyte...")
    
    try:
        print("[AIRBYTE CONNECTION] Checking for existing connections...")
        
        # Retry logic for listing connections
        max_retries = 3
        retry_delay = 5
        connections_resp = None
        
        for attempt in range(max_retries):
            try:
                connections_resp = await airbyte_request("GET", "/connections")
                break  # Success, exit retry loop
            except HTTPException as e:
                error_detail = str(e.detail) if hasattr(e, 'detail') else str(e)
                
                # Check if it's a timeout or 502 error
                if "ReadTimeout" in error_detail or "502" in str(e.status_code) or "timeout" in error_detail.lower():
                    if attempt < max_retries - 1:
                        print(f"⚠️  Timeout on attempt {attempt + 1}/{max_retries}, retrying in {retry_delay}s...")
                        await asyncio.sleep(retry_delay)
                        retry_delay *= 2  # Exponential backoff
                        continue
                # If not a timeout or last attempt, raise the error
                raise
        
        if not connections_resp:
            raise HTTPException(status_code=502, detail="Failed to retrieve connections after retries")
        
        connections = connections_resp.get("connections") or connections_resp.get("data") or []
        print(f"[AIRBYTE CONNECTION] Retrieved {len(connections)} connections")
        
        # Check if connection already exists
        for conn in connections:
            if conn.get("sourceId") == source_id and conn.get("destinationId") == destination_id:
                connection_id = conn.get("connectionId")
                print(f"✓ Found existing connection: {connection_id}")
                return connection_id
        
        # Create new connection
        print("[AIRBYTE CONNECTION] Creating new connection...")
        print(f"  Source ID: {source_id}")
        print(f"  Destination ID: {destination_id}")
        print(f"  Prefix (shop name): {schema_name}")
        
        connection_payload = {
            "sourceId": source_id,
            "destinationId": destination_id,
            "prefix":"",
            "schedule": {
                "scheduleType": "cron",
                "cronExpression": "0 0 12 * * ?"
            }
        }
        
        create_resp = await airbyte_request("POST", "/connections", connection_payload)
        conn_id = create_resp["connectionId"]
        print(f"✓ Created connection: {conn_id}")
        return conn_id
        
    except Exception as e:
        print(f"Error creating/getting connection: {e}")
        raise


async def provision_airbyte_for_shop(
    installation,  # ShopifyInstallation object
    schema_name: str,
    db: "AsyncSession"
) -> str:
    """
    Provision complete Airbyte pipeline for a Shopify installation.
    
    Steps:
    1. Create/get Shopify source
    2. Create/get Postgres destination
    3. Create/get connection
    4. Store connection ID in database
    5. Return connection ID for Airflow
    
    Args:
        installation: ShopifyInstallation object
        schema_name: PostgreSQL schema name
        db: Database session
    
    Returns:
        Airbyte connection ID
    """
    from datetime import datetime
    from sqlalchemy import select
    from models import ShopifyIngestion
    
    airbyte_config = _airbyte_config()
    if not airbyte_config["api_url"] or not airbyte_config["workspace_id"]:
        raise HTTPException(
            status_code=500,
            detail="Airbyte is not configured. Set AIRBYTE_URL and AIRBYTE_WORKSPACE_ID"
        )
    
    try:
        print(f"🔄 Starting Airbyte provisioning for shop: {installation.shop}")
        
        # Step 1: Create or get Shopify source
        source_id = await create_or_get_shopify_source(
            installation.shop,
            installation.access_token,
            db=db,
            installation_id=installation.id
        )
        
        # Step 2: Create or get Postgres destination (uses env AIRBYTE_PG_DESTINATION_ID if available)
        destination_id = await get_or_create_postgres_destination(
            schema_name,
            db=db,
            installation_id=installation.id
        )
        
        # Step 3: Create or get connection
        connection_id = await create_or_get_connection(
            source_id,
            destination_id,
            schema_name,
            db=db,
            installation_id=installation.id
        )
        
        # Step 4: Update ingestion record with connection ID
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
            await db.commit()
            print(f"✓ Updated ingestion record with source_id: {source_id}, destination_id: {destination_id}, connection_id: {connection_id}")
        
        print(f"✅ Airbyte provisioning complete. Connection ID: {connection_id}")
        return connection_id
        
    except Exception as e:
        print(f"❌ Airbyte provisioning failed: {e}")
        
        # Mark ingestion as failed
        stmt = select(ShopifyIngestion).where(
            ShopifyIngestion.installation_id == installation.id
        )
        result = await db.execute(stmt)
        ingestion = result.scalar_one_or_none()
        
        if ingestion:
            ingestion.status = "failed"
            ingestion.updated_at = datetime.now()
            await db.commit()
        
        raise HTTPException(
            status_code=502,
            detail=f"Airbyte provisioning failed: {str(e)}"
        )
