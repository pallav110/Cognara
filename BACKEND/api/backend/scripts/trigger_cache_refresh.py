
import asyncio
import json
from sqlalchemy import select, func
from config.database import db_manager
from models import Connection, ConnectionTablePreference
from services.cache import redis_manager, invalidate_cache_pattern

async def trigger_refresh(connection_id: int):
    # 1. Initialize DB and check state
    await db_manager.initialize_connection()
    async with db_manager.SessionLocal() as db:
        # Check selected count
        res = await db.execute(select(func.count(ConnectionTablePreference.id)).where(
            ConnectionTablePreference.connection_id == connection_id,
            ConnectionTablePreference.is_selected == 1
        ))
        selected_count = res.scalar()
        
        res = await db.execute(select(func.count(ConnectionTablePreference.id)).where(
            ConnectionTablePreference.connection_id == connection_id
        ))
        total_count = res.scalar()
        
        print(f"--- Database Check (Connection ID: {connection_id}) ---")
        print(f"Total tables in preferences: {total_count}")
        print(f"Selected tables: {selected_count}")
        
        if selected_count < 5 and total_count > 10:
            print("WARNING: Only a few tables are selected in the database. Are you sure your SQL update worked?")
            print("Try running: UPDATE connection_table_preferences SET is_selected = 1, selection_source = 'user' WHERE connection_id = 51;")

    # 2. Initialize Redis and invalidate
    print(f"\n--- Redis Cache Invalidation (Connection ID: {connection_id}) ---")
    await redis_manager.connect()
    
    # Patterns to invalidate
    patterns = [
        f"table_metadata:*:{connection_id}",
        f"table_names:{connection_id}",
        f"table_schema:{connection_id}:*"
    ]
    
    total_deleted = 0
    for pattern in patterns:
        count = await invalidate_cache_pattern(pattern)
        print(f"Invalidated pattern '{pattern}': {count} keys deleted")
        total_deleted += count
    
    print(f"\nTotal cache keys invalidated: {total_deleted}")
    print("The chat agent will now re-fetch the latest schema preferences from the database on its next run.")
    
    await redis_manager.close()

if __name__ == "__main__":
    import sys
    conn_id = 51
    if len(sys.argv) > 1:
        conn_id = int(sys.argv[1])
    asyncio.run(trigger_refresh(conn_id))
