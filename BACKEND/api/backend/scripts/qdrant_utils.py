import asyncio
import os
import sys
import logging
from sqlalchemy import select
from sqlalchemy.ext.asyncio import create_async_engine, AsyncSession
from sqlalchemy.orm import sessionmaker

# Add backend to path
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from services.document_context import refresh_company_context_from_url, refresh_company_document_context_from_url
from services.vector_db import search_context, init_qdrant_collection
from models import CompanyConfig, CompanyConfigDocument
from config.database import db_manager

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)

async def bulk_vectorize(company_code: str = None, force: bool = False):
    """Finds documents not yet vectorized (or all if force is True) and processes them."""
    init_qdrant_collection()
    await db_manager.initialize_connection()
    
    async with db_manager.SessionLocal() as db:
        # 1. Process CompanyConfig files
        stmt = select(CompanyConfig).where(CompanyConfig.config_file_url.isnot(None))
        if company_code:
            stmt = stmt.where(CompanyConfig.company_code == company_code)
        
        result = await db.execute(stmt)
        configs = result.scalars().all()
        for config in configs:
            if force or "[VECTORIZED IN QDRANT]" not in (config.config_file_context or ""):
                logger.info(f"Vectorizing CompanyConfig for {config.company_code}...")
                await refresh_company_context_from_url(db, config)
        
        # 2. Process CompanyConfigDocument rows
        stmt = select(CompanyConfigDocument)
        if company_code:
            stmt = stmt.where(CompanyConfigDocument.company_code == company_code)
            
        result = await db.execute(stmt)
        docs = result.scalars().all()
        for doc in docs:
            if force or "[VECTORIZED IN QDRANT]" not in (doc.context or ""):
                logger.info(f"Vectorizing Document {doc.id} for {doc.company_code}...")
                await refresh_company_document_context_from_url(db, doc)
        
        await db.commit()
    logger.info("Bulk vectorization complete.")

async def test_search(company_code: str, query: str):
    """Tests if Qdrant returns results for a given query."""
    init_qdrant_collection()
    logger.info(f"Testing search for company '{company_code}' with query: '{query}'")
    results = search_context(company_code, query, top_k=3)
    if results:
        print("\n--- Search Results ---")
        print(results)
        print("----------------------\n")
    else:
        print("\nNo results found in Qdrant.\n")

if __name__ == "__main__":
    import argparse
    parser = argparse.ArgumentParser(description="Qdrant Vector DB Manager")
    parser.add_argument("--action", choices=["migrate", "test"], default="migrate")
    parser.add_argument("--company", help="Company code for testing")
    parser.add_argument("--query", help="Query string for testing")
    parser.add_argument("--force", action="store_true", help="Force re-vectorization of even already-processed docs")
    
    args = parser.parse_args()
    
    if args.action == "migrate":
        asyncio.run(bulk_vectorize(company_code=args.company, force=args.force))
    elif args.action == "test":
        if not args.company or not args.query:
            print("Error: --company and --query are required for testing.")
        else:
            asyncio.run(test_search(args.company, args.query))
