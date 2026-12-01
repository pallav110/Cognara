import hashlib
import json
from services.cache import redis_manager, get_from_cache, set_in_cache
from services.schema_cache import invalidate_table_names_cache, invalidate_table_schema_cache
from services.llm_provider import get_llm_3_1_lite
from config.settings import CACHE_PREFIX_SCHEMA, CACHE_TTL_SCHEMA
from core.maven_db_guard import MavenDBAccessRestrictedError


# NOTE: Legacy archive — not mounted in main.py. External DB paths must use the guarded
# connection pool; never unguarded URI-based LangChain connects or other pool bypasses.


# Debug endpoint to check connection tables
@app.get("/debug/connection-tables/{connection_id}")
async def debug_connection_tables(
    connection_id: int,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user)
):
    """Debug endpoint to check what tables are available in a connection."""
    try:
        # Get the connection from database
        stmt = select(Connection).where(Connection.id == connection_id)
        result = await db.execute(stmt)
        connection = result.scalar_one_or_none()
        
        if not connection:
            raise HTTPException(status_code=404, detail="Connection not found")
        
        permission = await calculate_connection_permission(current_user, connection, db)
        if not permission:
            raise HTTPException(status_code=403, detail="Access denied")

        connection_details = {
            "type": connection.type,
            "host": connection.host,
            "port": connection.port,
            "database": connection.database,
            "username": connection.username,
            "encrypted_password": connection.encrypted_password,
        }

        if connection_id not in connection_pool.pools:
            established = await connection_pool.establish_connection(
                connection_id,
                connection_details,
            )
            if not established:
                raise HTTPException(status_code=500, detail="Failed to establish connection pool")

        pool_info = connection_pool.pools.get(connection_id)
        if not pool_info:
            raise HTTPException(status_code=500, detail="Connection pool not available")

        def get_langchain_tables():
            from langchain_community.utilities import SQLDatabase

            langchain_db = SQLDatabase(
                engine=pool_info["pool"],
                view_support=True,
                sample_rows_in_table_info=0,
            )
            available_tables = langchain_db.get_usable_table_names()
            table_info = langchain_db.get_table_info()
            return available_tables, table_info

        available_tables, table_info = await asyncio.to_thread(get_langchain_tables)
        
        return {
            "connection_id": connection_id,
            "connection_name": connection.connection_name,
            "database": connection.database,
            "host": connection.host,
            "port": connection.port,
            "available_tables": available_tables,
            "table_count": len(available_tables),
            "table_info": table_info
        }
        
    except MavenDBAccessRestrictedError:
        raise
    except Exception as e:
        import traceback
        return {
            "error": str(e),
            "traceback": traceback.format_exc(),
            "connection_id": connection_id
        }

# NOTE: Dashboard refresh endpoints moved to routers/dashboards.py:
# POST /dashboards/{dashboard_id}/refresh - refresh_dashboard_endpoint
# GET /dashboards/{dashboard_id}/refresh/stream - stream_dashboard_refresh

# Table Info Endpoints
@app.get("/table-info/{connection_id}")
async def get_table_info(
    connection_id: int,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user)
):
    """Get table info for a specific connection."""
    try:
        stmt = select(Connection).where(Connection.id == connection_id)
        result = await db.execute(stmt)
        connection = result.scalar_one_or_none()
        
        if not connection:
            raise HTTPException(status_code=404, detail="Connection not found")
            
        permission = await calculate_connection_permission(current_user, connection, db)
        if not permission:
            raise HTTPException(status_code=403, detail="Access denied")
        
        # Get all table info for this connection
        stmt = select(TableInfo).where(
            TableInfo.connection_id == connection_id,
            TableInfo.user_id == current_user.id
        )
        result = await db.execute(stmt)
        table_info = result.scalars().all()
        
        table_info_responses = []
        for info in table_info:
            try:
                response = TableInfoResponse.from_orm(info)
                table_info_responses.append(response)
            except Exception as e:
                print(f"Error converting table info {info.id}: {e}")
                continue
        
        return table_info_responses
        
    except Exception as e:
        print(f"Error fetching table info: {e}")
        return []

@app.post("/table-info/{connection_id}/fetch")
async def fetch_table_info(
    connection_id: int,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user)
):
    """
    Fetch and store table schema information for a connection.
    """
    # Verify connection exists and user has access
    stmt = select(Connection).where(Connection.id == connection_id)
    result = await db.execute(stmt)
    connection = result.scalar_one_or_none()
    
    if not connection:
        raise HTTPException(status_code=404, detail="Connection not found")
        
    permission = await calculate_connection_permission(current_user, connection, db)
    if not permission:
        raise HTTPException(status_code=403, detail="Access denied")
    
    try:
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
                raise HTTPException(status_code=500, detail="Failed to establish connection pool")
        
        # Fetch table schema information
        def fetch_tables_sync():
            tables = {}
            
            with connection_pool.pools[connection_id]["pool"].connect() as pool_conn:
                if connection.type.lower() in ["postgresql", "mysql"]:
                    # Build SQL query based on database type
                    if connection.type.lower() == "postgresql":
                        query_text = """
                            SELECT 
                                table_name,
                                column_name,
                                data_type,
                                is_nullable,
                                column_default
                            FROM information_schema.columns
                            WHERE table_schema = 'public'
                            ORDER BY table_name, ordinal_position
                        """
                        query = text(query_text)
                        result = pool_conn.execute(query)
                        columns = result.mappings().all()
                    else:  # MySQL
                        query_text = """
                            SELECT 
                                TABLE_NAME as table_name,
                                COLUMN_NAME as column_name,
                                DATA_TYPE as data_type,
                                IS_NULLABLE as is_nullable,
                                COLUMN_DEFAULT as column_default
                            FROM information_schema.COLUMNS
                            WHERE TABLE_SCHEMA = :dbname
                            ORDER BY TABLE_NAME, ORDINAL_POSITION
                        """
                        query = text(query_text)
                        result = pool_conn.execute(query, {"dbname": connection.database})
                        columns = result.mappings().all()
                    
                    # Organize columns by table
                    for col in columns:
                        table_name = col["table_name"]
                        if table_name not in tables:
                            tables[table_name] = []
                        tables[table_name].append({
                            "name": col["column_name"],
                            "type": col["data_type"],
                            "nullable": col["is_nullable"] == "YES",
                            "default": col["column_default"]
                        })
                else:
                    raise HTTPException(status_code=400, detail="Unsupported database type")
            
            return tables
        
        # Run in thread pool
        tables = await asyncio.to_thread(fetch_tables_sync)
        
        # Store table info in the application DB
        for table_name, columns_list in tables.items():
            # Check if table info already exists
            stmt = select(TableInfo).where(
                TableInfo.connection_id == connection_id,
                TableInfo.table_name == table_name,
                TableInfo.user_id == current_user.id
            )
            result = await db.execute(stmt)
            existing = result.scalar_one_or_none()
            
            schema_info = json.dumps(columns_list)
            
            if existing:
                # Update existing
                existing.schema_info = schema_info
            else:
                # Create new
                new_table_info = TableInfo(
                    user_id=current_user.id,
                    connection_id=connection_id,
                    database_name=connection.database,
                    table_name=table_name,
                    schema_info=schema_info,
                    description=""
                )
                db.add(new_table_info)
        
        await db.commit()
        
        # Invalidate schema cache to force regeneration with new tables
        await invalidate_schema_cache(connection_id)
        
        return {
            "success": True,
            "message": f"Fetched schema for {len(tables)} tables",
            "tables": list(tables.keys())
        }

    except MavenDBAccessRestrictedError:
        raise
    except Exception as e:
        await db.rollback()
        log_error(f"Failed to fetch table info for connection {connection_id}", e)
        raise HTTPException(status_code=500, detail=f"Failed to fetch table info: {str(e)}")
@app.put("/table-info/{table_info_id}/description", response_model=TableInfoResponse)
async def update_table_description(
    table_info_id: int,
    request: UpdateTableDescriptionRequest,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user)
):
    """Update table description."""
    stmt = select(TableInfo).where(
        TableInfo.id == table_info_id,
        TableInfo.user_id == current_user.id
    )
    result = await db.execute(stmt)
    table_info = result.scalar_one_or_none()
    
    if not table_info:
        raise HTTPException(status_code=404, detail="Table info not found")
    
    try:
        table_info.description = request.description
        table_info.updated_at = datetime.now(timezone.utc)
        
        await db.commit()
        await db.refresh(table_info)
        
        return TableInfoResponse.from_orm(table_info)
        
    except Exception as e:
        await db.rollback()
        log_error(f"Error updating table description {table_info_id}", e)
        raise HTTPException(status_code=500, detail="Failed to update table description")


# NOTE: Endpoints moved to routers/dashboards.py:
# POST /dashboards - create_dashboard
# GET /dashboards - get_user_dashboards  
# GET /dashboards/shared - get_shared_dashboards
# GET /dashboards/default - get_default_dashboard
# GET /dashboards/{dashboard_id} - get_dashboard_by_id
# PUT /dashboards/{dashboard_id} - update_dashboard
# DELETE /dashboards/{dashboard_id} - delete_dashboard
# NOTE: PDF endpoints moved to routers/dashboards.py:
# GET /dashboards/{dashboard_id}/export/pdf - export_dashboard_pdf
# POST /dashboards/share-pdf - share_dashboard_pdf

# NOTE: Widget endpoints moved to routers/dashboards.py:
# POST /dashboards/save - save_dashboard (config only, no widget creation)
# POST /dashboards/save-to-dashboard - save_to_dashboard (explicit widget upsert)
# DELETE /dashboards/{dashboard_id}/widgets/{widget_id} - delete_dashboard_widget
# PUT /dashboards/{dashboard_id}/widgets/{widget_id}/title - update_widget_title
# PUT /dashboards/{dashboard_id}/widgets/{widget_id} - update_widget_axes


# MongoDB AI Query Endpoints
@app.post("/mongodb/generate-query", tags=["MongoDB AI"])
def generate_mongodb_query_endpoint(
    request: MongoDBQueryRequest,
    current_user: User = Depends(get_current_user)
):
    """Generate MongoDB query from natural language prompt"""
    try:
        # This would contain the actual MongoDB query generation logic
        # For now, return a placeholder response
        return {
            "success": True,
            "query": f"db.{request.user_prompt.split()[0]}.find()",
            "explanation": "Generated MongoDB query based on your prompt",
            "prompt": request.user_prompt
        }
        
    except Exception as e:
        return {
            "success": False,
            "error": str(e),
            "prompt": request.user_prompt
        }



# =============================================================================
# NOTE: Dashboard Versioning endpoints moved to routers/dashboards.py:
# GET /dashboards/{dashboard_id}/versions - get_dashboard_versions
# GET /dashboards/{dashboard_id}/versions/detailed - get_detailed_dashboard_versions
# POST /dashboards/revert/{version_id} - revert_dashboard_to_version
# GET /dashboards/{dashboard_id}/can-undo - can_undo_dashboard_modification
# GET /dashboards/{dashboard_id}/versions/stats - get_dashboard_version_stats
# POST /dashboards/{dashboard_id}/versions/cleanup - cleanup_dashboard_versions
# DELETE /dashboards/{dashboard_id}/versions/{version_id} - delete_dashboard_version
# =============================================================================

    
# Ecommerce Dashboard Template Management
@app.get("/ecommerce/templates")
def get_ecommerce_templates():
    """Get all ecommerce dashboard KPI templates"""
    try:
        session = db_manager.get_session()
        templates = session.query(EcommerceDashboardTemplate).filter(
            EcommerceDashboardTemplate.is_active == 1
        ).all()
        
        result = []
        for template in templates:
            result.append({
                "id": template.id,
                "kpi_name": template.kpi_name,
                "widget_type": template.widget_type,
                "layout_config": template.layout_config,
                "kpi_category": template.kpi_category,
                "definition": template.definition,
                "is_active": template.is_active,
                "created_at": template.created_at.isoformat() if template.created_at else None,
                "updated_at": template.updated_at.isoformat() if template.updated_at else None
            })
        
        session.close()
        return {"templates": result, "total": len(result)}
        
    except Exception as e:
        log_error("Error fetching ecommerce templates", e)
        raise HTTPException(status_code=500, detail=f"Error fetching templates: {str(e)}")

@app.get("/ecommerce/templates/{template_id}")
def get_ecommerce_template(template_id: int):
    """Get a specific ecommerce dashboard KPI template"""
    try:
        session = db_manager.get_session()
        template = session.query(EcommerceDashboardTemplate).filter(
            EcommerceDashboardTemplate.id == template_id,
            EcommerceDashboardTemplate.is_active == 1
        ).first()
        
        if not template:
            session.close()
            raise HTTPException(status_code=404, detail="Template not found")
        
        result = {
            "id": template.id,
            "kpi_name": template.kpi_name,
            "widget_type": template.widget_type,
            "layout_config": template.layout_config,
            "kpi_category": template.kpi_category,
            "definition": template.definition,
            "is_active": template.is_active,
            "created_at": template.created_at.isoformat() if template.created_at else None,
            "updated_at": template.updated_at.isoformat() if template.updated_at else None
        }
        
        session.close()
        return result
        
    except HTTPException:
        raise
    except Exception as e:
        log_error("Error fetching ecommerce template", e)
        raise HTTPException(status_code=500, detail=f"Error fetching template: {str(e)}")

@app.get("/ecommerce/templates/category/{category}")
def get_ecommerce_templates_by_category(category: str):
    """Get ecommerce dashboard KPI templates by category"""
    try:
        session = db_manager.get_session()
        templates = session.query(EcommerceDashboardTemplate).filter(
            EcommerceDashboardTemplate.kpi_category == category,
            EcommerceDashboardTemplate.is_active == 1
        ).all()
        
        result = []
        for template in templates:
            result.append({
                "id": template.id,
                "kpi_name": template.kpi_name,
                "widget_type": template.widget_type,
                "layout_config": template.layout_config,
                "kpi_category": template.kpi_category,
                "definition": template.definition,
                "is_active": template.is_active,
                "created_at": template.created_at.isoformat() if template.created_at else None,
                "updated_at": template.updated_at.isoformat() if template.updated_at else None
            })
        
        session.close()
        return {"templates": result, "total": len(result), "category": category}
        
    except Exception as e:
        log_error("Error fetching ecommerce templates by category", e)
        raise HTTPException(status_code=500, detail=f"Error fetching templates: {str(e)}")

@app.post("/ecommerce/templates")
def create_ecommerce_template(template_data: dict):
    """Create a new ecommerce dashboard KPI template"""
    try:
        session = db_manager.get_session()
        
        # Validate required fields for the new model structure
        required_fields = ["kpi_name", "widget_type", "kpi_category", "definition"]
        for field in required_fields:
            if field not in template_data or not template_data[field]:
                session.close()
                raise HTTPException(status_code=400, detail=f"Missing required field: {field}")
        
        # Check if KPI name already exists
        existing = session.query(EcommerceDashboardTemplate).filter(
            EcommerceDashboardTemplate.kpi_name == template_data["kpi_name"]
        ).first()
        
        if existing:
            session.close()
            raise HTTPException(status_code=400, detail="KPI name already exists")
        
        # Create new template using the correct fields
        new_template = EcommerceDashboardTemplate(
            kpi_name=template_data["kpi_name"],
            widget_type=template_data["widget_type"],
            layout_config=json.dumps(template_data.get("layout_config")) if template_data.get("layout_config") else None,
            kpi_category=template_data["kpi_category"],
            definition=template_data["definition"],
            is_active=template_data.get("is_active", 1)
        )
        
        session.add(new_template)
        session.commit()
        session.refresh(new_template)
        
        result = {
            "id": new_template.id,
            "kpi_name": new_template.kpi_name,
            "widget_type": new_template.widget_type,
            "layout_config": new_template.layout_config,
            "kpi_category": new_template.kpi_category,
            "definition": new_template.definition,
            "is_active": new_template.is_active,
            "created_at": new_template.created_at.isoformat() if new_template.created_at else None,
            "updated_at": new_template.updated_at.isoformat() if new_template.updated_at else None
        }
        
        session.close()
        return {"message": "Template created successfully", "template": result}
        
    except HTTPException:
        raise
    except Exception as e:
        log_error("Error creating ecommerce template", e)
        raise HTTPException(status_code=500, detail=f"Error creating template: {str(e)}")
    
@app.put("/ecommerce/templates/{template_id}")
def update_ecommerce_template(template_id: int, template_data: dict):
    """Update an existing ecommerce dashboard KPI template"""
    try:
        session = db_manager.get_session()
        
        template = session.query(EcommerceDashboardTemplate).filter(
            EcommerceDashboardTemplate.id == template_id
        ).first()
        
        if not template:
            session.close()
            raise HTTPException(status_code=404, detail="Template not found")
        
        # Update fields if provided, using the correct model attributes
        if "kpi_name" in template_data:
            template.kpi_name = template_data["kpi_name"]
        if "widget_type" in template_data:
            template.widget_type = template_data["widget_type"]
        if "layout_config" in template_data:
            template.layout_config = json.dumps(template_data["layout_config"]) if template_data.get("layout_config") else None
        if "kpi_category" in template_data:
            template.kpi_category = template_data["kpi_category"]
        if "definition" in template_data:
            template.definition = template_data["definition"]
        if "is_active" in template_data:
            template.is_active = template_data["is_active"]
        
        template.updated_at = datetime.now(timezone.utc)
        
        session.commit()
        session.refresh(template)
        
        result = {
            "id": template.id,
            "kpi_name": template.kpi_name,
            "widget_type": template.widget_type,
            "layout_config": template.layout_config,
            "kpi_category": template.kpi_category,
            "definition": template.definition,
            "is_active": template.is_active,
            "created_at": template.created_at.isoformat() if template.created_at else None,
            "updated_at": template.updated_at.isoformat() if template.updated_at else None
        }
        
        session.close()
        return {"message": "Template updated successfully", "template": result}
        
    except HTTPException:
        raise
    except Exception as e:
        log_error("Error updating ecommerce template", e)
        raise HTTPException(status_code=500, detail=f"Error updating template: {str(e)}")

@app.delete("/ecommerce/templates/{template_id}")
def delete_ecommerce_template(template_id: int):
    """Delete an ecommerce dashboard KPI template (soft delete)"""
    try:
        session = db_manager.get_session()
        
        template = session.query(EcommerceDashboardTemplate).filter(
            EcommerceDashboardTemplate.id == template_id
        ).first()
        
        if not template:
            session.close()
            raise HTTPException(status_code=404, detail="Template not found")
        
        # Soft delete - set is_active to 0
        template.is_active = 0
        template.updated_at = datetime.now(timezone.utc)
        
        session.commit()
        session.close()
        
        return {"message": "Template deleted successfully"}
        
    except HTTPException:
        raise
    except Exception as e:
        log_error("Error deleting ecommerce template", e)
        raise HTTPException(status_code=500, detail=f"Error deleting template: {str(e)}")

@app.get("/ecommerce/templates/categories")
def get_ecommerce_template_categories():
    """Get all available KPI categories for ecommerce dashboard templates"""
    try:
        session = db_manager.get_session()
        categories = session.query(EcommerceDashboardTemplate.kpi_category).filter(
            EcommerceDashboardTemplate.is_active == 1
        ).distinct().all()
        
        result = [category[0] for category in categories]
        session.close()
        
        return {"categories": result, "total": len(result)} 
        
    except Exception as e:
        log_error("Error fetching ecommerce template categories", e)
        raise HTTPException(status_code=500, detail=f"Error fetching categories: {str(e)}")

async def get_schema_fingerprint(connection_id: int, db: AsyncSession) -> str:
    """
    Get or generate schema fingerprint for a connection.
    The fingerprint is cached to avoid frequent database queries.
    """
    cache_key = f"{CACHE_PREFIX_SCHEMA}:{connection_id}"
    
    # Try to get from cache first
    cached_fingerprint = await get_from_cache(cache_key)
    if cached_fingerprint and "fingerprint" in cached_fingerprint:
        return cached_fingerprint["fingerprint"]
    
    try:        
        # Query all tables for this connection
        stmt = select(TableInfo).where(TableInfo.connection_id == connection_id)
        result = await db.execute(stmt)
        tables = result.scalars().all()
        
        if not tables:
            # No tables yet - use connection ID as fingerprint
            fallback_fingerprint = hashlib.md5(f"empty:{connection_id}".encode()).hexdigest()[:16]
            await set_in_cache(cache_key, {"fingerprint": fallback_fingerprint}, ttl=CACHE_TTL_SCHEMA)
            return fallback_fingerprint
        
        # Create fingerprint from table names and schemas
        table_signatures = []
        for table in tables:
            if isinstance(table.schema_info, str):
                try:
                    schema_info = json.loads(table.schema_info)
                except json.JSONDecodeError:
                    schema_info = []
            else:
                schema_info = table.schema_info or []
            
            if isinstance(schema_info, dict) and "columns" in schema_info:
                columns = schema_info["columns"]
            elif isinstance(schema_info, list):
                columns = schema_info
            else:
                columns = []
            
            # Extract column names
            if columns and isinstance(columns[0], dict):
                column_names = sorted([col.get("name", "") for col in columns])
            elif columns and isinstance(columns[0], str):
                column_names = sorted(columns)
            else:
                column_names = []
            
            # Create table signature: "table_name:col1,col2,col3"
            table_sig = f"{table.table_name}:{','.join(column_names)}"
            table_signatures.append(table_sig)
        
        # Sort table signatures to ensure consistent ordering
        schema_str = ";".join(sorted(table_signatures))
        
        # Generate MD5 hash (first 16 characters)
        fingerprint = hashlib.md5(schema_str.encode()).hexdigest()[:16]
        
        # Cache the fingerprint
        await set_in_cache(
            cache_key, 
            {"fingerprint": fingerprint, "table_count": len(tables)}, 
            ttl=CACHE_TTL_SCHEMA
        )
        
        return fingerprint
        
    except Exception as e:
        print(f"⚠️  Error generating schema fingerprint for connection {connection_id}: {e}")
        # Return a connection-based fallback to prevent crashes
        fallback_fingerprint = hashlib.md5(str(connection_id).encode()).hexdigest()[:16]
        return fallback_fingerprint


async def invalidate_schema_cache(connection_id: int):
    """
    Invalidate schema cache when tables are modified.
    Also invalidates all query caches for this connection.
    """    
    # 1. Invalidate the schema fingerprint cache
    schema_key = f"{CACHE_PREFIX_SCHEMA}{connection_id}"
    if redis_manager.redis_client:
        deleted = await redis_manager.redis_client.delete(schema_key)
        if deleted:
            print(f"   ✅ Deleted schema fingerprint cache")
    
    # 2. Invalidate table names and schema caches
    await invalidate_table_names_cache(connection_id)
    await invalidate_table_schema_cache(connection_id)
    
async def refresh_schema_fingerprint(connection_id: int, db: AsyncSession) -> str:
    """
    Force refresh the schema fingerprint for a connection.
    Useful after schema changes to immediately update the cache.
    """
    # First invalidate the old cache
    await invalidate_schema_cache(connection_id)
    
    # Then generate and cache the new fingerprint
    new_fingerprint = await get_schema_fingerprint(connection_id, db)
        
    return new_fingerprint

### Insights Streaming Logic
async def generate_insight_stream(
    dashboard_id: int,
    widget_id: int,
    user: User,  # Changed from user_id: int to user: User object
    force_refresh: bool
) -> AsyncGenerator[str, None]:
    """
    Fetch -> Hash -> Redis Check -> LLM Stream -> Redis Save
    """
    
    async with db_manager.SessionLocal() as db:
        # 1. Validation & Data Fetching
        stmt = (
            select(DashboardWidget)
            .join(Dashboard, DashboardWidget.dashboard_id == Dashboard.id)
            .options(
                selectinload(DashboardWidget.chart),
                selectinload(DashboardWidget.dashboard)
            )
            .where(
                DashboardWidget.id == widget_id,
                Dashboard.id == dashboard_id
                # REMOVED strict user_id check: Dashboard.user_id == user.id
            )
        )
        result = await db.execute(stmt)
        widget = result.scalar_one_or_none()

        if not widget or not widget.dashboard:
            yield f"data: {json.dumps({'type': 'error', 'data': 'Widget or Dashboard not found.'})}\n\n"
            return
            
        # RBAC Check
        permission = await calculate_effective_permission(user, widget.dashboard, db)
        if not permission:
            yield f"data: {json.dumps({'type': 'error', 'data': 'Access denied.'})}\n\n"
            return
            
        if not widget.chart:
            yield f"data: {json.dumps({'type': 'error', 'data': 'Widget is not linked to a chart.'})}\n\n"
            return

        # 2. Cache Resolution (Hash computation)
        raw_data = widget.chart.chart_data
        if not raw_data:
            yield f"data: {json.dumps({'type': 'error', 'data': 'No data available to analyze.'})}\n\n"
            return

        try:
            data_json = json.loads(raw_data) if isinstance(raw_data, str) else raw_data
        except json.JSONDecodeError:
            yield f"data: {json.dumps({'type': 'error', 'data': 'Invalid Data Format.'})}\n\n"
            return

        data_hash = compute_data_hash(data_json)
        cache_key = f"insights:{widget_id}:{data_hash}"

        # 3. Redis Check (Hit)
        if not force_refresh and redis_manager.redis_client:
            cached_insight = await redis_manager.redis_client.get(cache_key)
            if cached_insight:
                # Immediate Streaming of cached content using JSON format
                response_text = cached_insight.decode('utf-8') if isinstance(cached_insight, bytes) else str(cached_insight)
                json_payload = json.dumps({"type": "content", "data": response_text})
                yield f"data: {json_payload}\n\n"
                yield f"data: {json.dumps({'type': 'done'})}\n\n"
                return

        # 4. Prompt Construction (Miss)
        data_sample = extract_data_sample(data_json, limit=10)
        
        # Safety: ensure all values are strings (chart_type, sql_query, etc. can be lists in DB)
        def _to_str(val, fallback="N/A"):
            if val is None:
                return fallback
            if isinstance(val, list):
                return ", ".join(str(v) for v in val) if val else fallback
            return str(val)
        
        user_content = construct_user_prompt(
            widget_title=_to_str(widget.title, "Untitled"),
            chart_type=_to_str(widget.chart.chart_type, "chart"),
            sql_query=_to_str(widget.chart.sql_query, "N/A"),
            data_sample=_to_str(data_sample, "No data available")
        )

        messages = [
            SystemMessage(content=SYSTEM_PROMPT),
            HumanMessage(content=user_content)
        ]

        # 5. Streaming Generation & Storage
        full_response = ""
        try:
            # Using Gemini 3.1 Flash Lite for faster insight generation
            async for chunk in get_llm_3_1_lite().astream(messages):
                content = chunk.content
                # Gemini models can return content as a list of content blocks
                # e.g. [{'type': 'text', 'text': 'actual content'}, ...]
                if isinstance(content, list):
                    parts = []
                    for block in content:
                        if isinstance(block, dict):
                            parts.append(block.get("text", ""))
                        else:
                            parts.append(str(block))
                    content = "".join(parts)
                if content:
                    full_response += content
                    # Use JSON encoding to preserve newlines as \n escape sequences
                    # The frontend should parse: JSON.parse(event.data).content
                    json_payload = json.dumps({"type": "content", "data": content})
                    yield f"data: {json_payload}\n\n"
            
            # Send completion signal
            yield f"data: {json.dumps({'type': 'done'})}\n\n"
            
            # Save to Redis with 1-Hour TTL
            if redis_manager.redis_client and full_response:
                await redis_manager.redis_client.setex(cache_key, 3600, full_response)

        except Exception as e:
            error_payload = json.dumps({"type": "error", "data": str(e)})
            yield f"data: {error_payload}\n\n"
                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                        

async def get_widget_insight_text(
    dashboard_id: int,
    widget_id: int,
    user: User,
    force_refresh: bool = False
) -> Optional[str]:
    """
    Get the full insight text for a widget (non-streaming version).
    Returns None if there's an error or no data.
    
    Args:
        user: User object (required for RBAC permission checks)
    """
    try:
        full_insight = ""
        async for chunk in generate_insight_stream(dashboard_id, widget_id, user, force_refresh):
            # Parse the SSE format: "data: {json}\n\n"
            if chunk.startswith("data: "):
                json_str = chunk[6:].strip()
                try:
                    data = json.loads(json_str)
                    if data.get("type") == "content":
                        full_insight += data.get("data", "")
                    elif data.get("type") == "error":
                        return None
                    elif data.get("type") == "done":
                        break
                except json.JSONDecodeError:
                    continue
        
        return full_insight if full_insight else None
    except Exception as e:
        print(f"Error getting widget insight: {e}")
        return None

# Context (Get Eligible Widgets)
async def get_dashboard_insights_context(
    dashboard_id: int,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user)
):
    """
    Returns a list of widgets on the dashboard that are eligible for AI insights.
    Used by the frontend to know where to show the "Summarize" button.
    """
    # Verify Dashboard Ownership/Permissions (RBAC)
    dashboard_check = await db.execute(
        select(Dashboard).where(Dashboard.id == dashboard_id)
    )
    dashboard = dashboard_check.scalar_one_or_none()
    
    if not dashboard:
        raise HTTPException(status_code=404, detail="Dashboard not found")

    permission = await calculate_effective_permission(current_user, dashboard, db)
    if not permission:
        raise HTTPException(status_code=403, detail="Access denied")

    # Fetch Widgets
    stmt = select(DashboardWidget).where(
        DashboardWidget.dashboard_id == dashboard_id
    )
    result = await db.execute(stmt)
    widgets = result.scalars().all()

    # Construct Response
    response = []
    for w in widgets:
        if w.chart_id:
            response.append(InsightContextResponse(
                widget_id=w.id,
                title=w.title
            ))
    
    return response


# Generate (Stream Insights) 

async def generate_widget_insights(
    dashboard_id: int,
    widget_id: int,
    request_body: InsightGenerationRequest = InsightGenerationRequest(force_refresh=False),
    current_user: User = Depends(get_current_user)
):
    """
    Streams AI-generated insights for a specific widget.
    """
    # The generator handles ownership validation, data fetching, hashing, and streaming.
    stream_generator = generate_insight_stream(
        dashboard_id=dashboard_id,
        widget_id=widget_id,
        user=current_user,
        force_refresh=request_body.force_refresh
    )
    
    return StreamingResponse(
        stream_generator,
        media_type="text/event-stream",
        headers={
            "X-Accel-Buffering": "no", 
            "Cache-Control": "no-cache",
            "Connection": "keep-alive"
        }
    )
