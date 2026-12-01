
import asyncio
from sqlalchemy import select
from config.database import db_manager
from models import User, Connection
from services.connection_metadata_service import sync_connection_table_metadata_for_user

async def warm_cache(user_id: int, connection_id: int):
    await db_manager.initialize_connection()
    async with db_manager.SessionLocal() as db:
        # Load user and connection
        user_res = await db.execute(select(User).where(User.id == user_id))
        user = user_res.scalar_one_or_none()
        
        conn_res = await db.execute(select(Connection).where(Connection.id == connection_id))
        conn = conn_res.scalar_one_or_none()
        
        if not user or not conn:
            print(f"User {user_id} or Connection {connection_id} not found.")
            return
        
        print(f"🔥 Warming cache for User: {user.username} (ID: {user.id}), Connection: {conn.connection_name} (ID: {conn.id})")
        
        from services.cache import redis_manager
        await redis_manager.connect()
        try:
            result = await sync_connection_table_metadata_for_user(
                db=db,
                user=user,
                connection=conn,
                force_refresh=True
            )
        finally:
            await redis_manager.close()
        
        if result.get('tables'):
            all_names = [t['table_name'] for t in result['tables']]
            print(f"Tables injected: {len(all_names)}")
            print(f"Is 'Stop_Loss_Report' in result? {'Stop_Loss_Report' in all_names}")
            print(f"Sample tables: {all_names[:5]}")

if __name__ == "__main__":
    import sys
    u_id = 55
    c_id = 36
    if len(sys.argv) > 2:
        u_id = int(sys.argv[1])
        c_id = int(sys.argv[2])
    
    asyncio.run(warm_cache(u_id, c_id))
