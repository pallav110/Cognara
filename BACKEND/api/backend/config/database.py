"""
Database Connection Management

Handles async database connections, session management, and connection pools.
"""
import asyncio
import logging
import os
from typing import AsyncGenerator

from sqlalchemy.ext.asyncio import create_async_engine, async_sessionmaker, AsyncSession
from sqlalchemy.orm import declarative_base

from config.settings import DB_USER, DB_PASSWORD, DB_HOST, DB_PORT, DB_NAME

logger = logging.getLogger(__name__)


# =============================================================================
# SQLAlchemy Base
# =============================================================================
Base = declarative_base()


# =============================================================================
# Database Connection Manager
# =============================================================================
class DatabaseConnectionManager:
    """
    Manages the async database connection pool for the primary MySQL database.
    """
    
    def __init__(self):
        self.engine = None
        self.SessionLocal = None
        self.connection_lock = asyncio.Lock()
    
    def get_database_url(self) -> str:
        """Get the async MySQL database URL.

        No read/write timeouts in the query string: SQLAlchemy's aiomysql
        dialect passes every URL parameter straight to `aiomysql.connect()`,
        which accepts only `connect_timeout` -- anything else raises
        `TypeError: connect() got an unexpected keyword argument`.
        """
        return f"mysql+aiomysql://{DB_USER}:{DB_PASSWORD}@{DB_HOST}:{DB_PORT}/{DB_NAME}"

    def _connect_args(self) -> dict:
        """Driver connect arguments with a bounded socket timeout.

        Without a `connect_timeout`, aiomysql's TCP connect blocks for the
        OS default (minutes) when the database host is unreachable -- a
        firewalled port or a blackholed route. `pool_timeout` only bounds
        how long a caller waits for a *pool slot*, not the connect itself,
        so an unreachable database hung the process instead of failing
        fast.

        Only `connect_timeout` is passed here: `aiomysql.connect()` accepts
        that one, but not `read_timeout` / `write_timeout` (passing them
        raises `TypeError: connect() got an unexpected keyword argument`).
        """
        timeout = int(os.getenv("DB_CONNECT_TIMEOUT_SECONDS", "5") or 5)
        return {"connect_timeout": timeout}

    async def initialize_connection(self):
        """Initialize the async database connection pool."""
        try:
            async with self.connection_lock:
                database_url = self.get_database_url()
                print(f"Initializing async database connection to {DB_HOST}:{DB_PORT}/{DB_NAME}")

                self.engine = create_async_engine(
                    database_url,
                    connect_args=self._connect_args(),
                    pool_size=5,
                    max_overflow=10,
                    pool_timeout=30,
                    pool_recycle=3600,
                    pool_pre_ping=True,
                    echo=False
                )
                
                self.SessionLocal = async_sessionmaker(
                    bind=self.engine,
                    class_=AsyncSession,
                    expire_on_commit=False
                )
                
                print("Async database connection manager initialized successfully")
        except Exception as e:
            print(f"FATAL: Error initializing async database connection: {e}")
            raise
    
    async def refresh_connection(self):
        """Hard reset of the connection pool."""
        try:
            async with self.connection_lock:
                print("Performing a hard refresh of the database connection pool...")
                
                if self.engine:
                    await self.engine.dispose()
                
                await self.initialize_connection()
                print("Database connection pool refreshed successfully")
                
        except Exception as e:
            print(f"FATAL: Error refreshing database connection: {e}")
            raise


# =============================================================================
# Global Instance
# =============================================================================
db_manager = DatabaseConnectionManager()


async def rollback_db_session(session: AsyncSession) -> None:
    """Roll back an open transaction before returning a connection to the pool."""
    try:
        if session.in_transaction():
            await session.rollback()
    except Exception:
        logger.debug("Session rollback skipped during cleanup", exc_info=True)


# =============================================================================
# Database Session Dependency
# =============================================================================
async def get_db() -> AsyncGenerator[AsyncSession, None]:
    """
    FastAPI dependency that yields a database session.
    Ensures uncommitted transactions are rolled back before cleanup.
    """
    if db_manager.SessionLocal is None:
        await db_manager.initialize_connection()

    async with db_manager.SessionLocal() as session:
        try:
            yield session
        except Exception:
            await rollback_db_session(session)
            raise
        finally:
            await rollback_db_session(session)
