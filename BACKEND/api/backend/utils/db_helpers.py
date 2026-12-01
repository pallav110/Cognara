from sqlalchemy import text
from sqlalchemy.engine import Connection as SQLAlchemyConnection
from typing import List, Dict, Any, Optional, Union
import psycopg2
import pymysql
from pymysql.cursors import DictCursor
import asyncio
from config.settings import PG_HOST, PG_PORT, PG_USER, PG_PASSWORD, PG_DATABASE


# PostgreSQL Helpers

async def get_pg_connection(sslmode: Optional[str] = None, options: Optional[str] = None):
    """Get a raw psycopg2 connection to the application database."""
    kwargs = {
        "host": PG_HOST,
        "port": PG_PORT,
        "user": PG_USER,
        "password": PG_PASSWORD,
        "dbname": PG_DATABASE,
    }
    if sslmode:
        kwargs["sslmode"] = sslmode
    if options:
        kwargs["options"] = options
    return await asyncio.to_thread(psycopg2.connect, **kwargs)

def get_postgres_tables(connection, schema_name: Optional[str] = None) -> List[Dict[str, str]]:
    """Get all tables from a PostgreSQL database using an SQLAlchemy connection object."""
    try:
        if schema_name:
            # Get tables from specific schema
            query = text("""
                SELECT tablename FROM pg_tables 
                WHERE schemaname = :schema_name 
                ORDER BY tablename
            """)
            result = connection.execute(query, {"schema_name": schema_name})
        else:
            # Get tables from all schemas (excluding system schemas)
            query = text("""
                SELECT tablename FROM pg_tables 
                WHERE schemaname NOT IN ('information_schema', 'pg_catalog') 
                ORDER BY tablename
            """)
            result = connection.execute(query)
        return [{"name": row[0]} for row in result.fetchall()]
    except Exception as e:
        print(f"Error getting PostgreSQL tables: {e}")
        return []

def get_postgres_tables_by_schema(schema_name: str) -> List[Dict[str, str]]:
    """Get all tables from a specific PostgreSQL schema using a raw connection."""
    try:
        # Establish a synchronous connection for schema introspection

        
        conn = psycopg2.connect(
            host=PG_HOST,
            port=PG_PORT,
            user=PG_USER,
            password=PG_PASSWORD,
            dbname=PG_DATABASE
        )
        conn.autocommit = True
        with conn.cursor() as cur:
            cur.execute("""
                SELECT tablename 
                FROM pg_tables 
                WHERE schemaname = %s 
                ORDER BY tablename
            """, (schema_name,))
            tables = [{"name": row[0]} for row in cur.fetchall()]
        conn.close()
        return tables
    except Exception as e:
        print(f"Error getting PostgreSQL tables for schema {schema_name}: {e}")
        return []

# MySQL Helpers

def get_mysql_tables(connection, database_name: str) -> List[Dict[str, Any]]:
    """Get all tables from a MySQL database using an SQLAlchemy connection object."""
    try:
        query = text("""
            SELECT 
                TABLE_SCHEMA as schema_name, TABLE_NAME as table_name,
                TABLE_TYPE as table_type, ENGINE as engine,
                TABLE_ROWS as table_rows, DATA_LENGTH as data_length,
                INDEX_LENGTH as index_length, CREATE_TIME as create_time,
                TABLE_COMMENT as table_comment
            FROM information_schema.TABLES 
            WHERE TABLE_SCHEMA = :db_name
            ORDER BY TABLE_SCHEMA, TABLE_NAME
        """)
        
        result = connection.execute(query, {'db_name': database_name})
        tables = result.mappings().all()
        
        tables_list = []
        for table in tables:
            tables_list.append({
                "name": table['table_name'],
                "schema": table['schema_name'],
                "tableType": table['table_type'],
                "engine": table['engine'],
                "tableRows": table.get('table_rows', 0) or 0,
                "dataLength": table.get('data_length', 0) or 0,
                "indexLength": table.get('index_length', 0) or 0,
                "tableComment": table['table_comment']
            })
        
        return tables_list
        
    except Exception as e:
        print(f"Error getting MySQL tables: {e}")
        import traceback
        traceback.print_exc()
        return []

def get_mysql_table_data(connection, table_name: str, limit: Optional[int] = None, offset: Optional[int] = None):
    """Get paginated data from a MySQL table using a raw connection (pymysql)."""
    try:
        # Use raw pymysql connection to support DictCursor

        cursor = connection.cursor(DictCursor)
        
        if limit is not None and offset is not None:
            query = f"SELECT * FROM `{table_name}` LIMIT %s OFFSET %s"
            cursor.execute(query, (limit, offset))
        else:
            query = f"SELECT * FROM `{table_name}`"
            cursor.execute(query)
        
        rows = cursor.fetchall()
        data = [dict(row) for row in rows]
        cursor.close()
        
        columns = list(data[0].keys()) if data else []
        return data, columns
        
    except Exception as e:
        print(f"Error getting MySQL table data: {e}")
        return [], []

# MongoDB Helpers

def get_mongodb_collections(client, database_name: str) -> List[Dict[str, Any]]:
    """Get all collections from a MongoDB database using a pymongo client."""
    try:
        print(f"Getting collections for database: {database_name}")
        db = client[database_name]
        
        from metakb.drivers.mongo.sampling import list_authorized_collection_names

        collections = list_authorized_collection_names(db)
        print(f"Found {len(collections)} collections: {collections}")
        
        collections_info = []
        for collection_name in collections:
            try:
                collection = db[collection_name]
                stats = db.command("collstats", collection_name)
                
                collection_info = {
                    "name": collection_name,
                    "schema": "default",
                    "owner": "mongodb",
                    "hasIndexes": len(list(collection.list_indexes())) > 1,
                    "hasRules": False,
                    "hasTriggers": False,
                    "rowSecurity": False,
                    "documentCount": stats.get("count", 0),
                    "size": stats.get("size", 0),
                    "avgObjSize": stats.get("avgObjSize", 0)
                }
                collections_info.append(collection_info)
                
            except Exception as e:
                print(f"Error processing collection {collection_name}: {e}")
                collections_info.append({
                    "name": collection_name,
                    "error": str(e)
                })
                
        return collections_info
    except Exception as e:
        print(f"Error getting MongoDB collections: {e}")
        return []

def sanitize_shop_to_slug(shop_domain: str) -> str:
    """Sanitize shopify domain to a safe slug for schema names."""
    if not shop_domain:
        return ""
    return shop_domain.replace(".myshopify.com", "").replace(".", "_").replace("-", "_")
