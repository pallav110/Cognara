# database.py
# ─────────────────────────────────────────────────────────────────────────────
# This file sets up the connection to our SQLite database (hitl.db).
# SQLite is a simple file-based database — no separate server needed.
# SQLAlchemy is the Python library we use to talk to it without writing raw SQL.
# ─────────────────────────────────────────────────────────────────────────────

from sqlalchemy import create_engine
from sqlalchemy.orm import declarative_base, sessionmaker

# Path to the SQLite file. The file lives at hitl/backend/hitl.db
DATABASE_URL = "sqlite:///./hitl.db"

# The "engine" is the actual connection to the database file.
# check_same_thread=False is required for SQLite when used with FastAPI
# because FastAPI handles multiple requests on different threads.
engine = create_engine(DATABASE_URL, connect_args={"check_same_thread": False})

# SessionLocal is a factory that creates a new database session for each request.
# A "session" is like a temporary workspace — you read/write through it,
# then commit (save) or rollback (undo) at the end.
SessionLocal = sessionmaker(bind=engine, autoflush=False, autocommit=False)

# Base is the parent class all our database models (tables) inherit from.
# When we call Base.metadata.create_all(), it creates all the tables in the DB.
Base = declarative_base()


def get_db():
    """
    Dependency injected into every FastAPI route that needs the database.

    How it works:
    - Opens a new session at the start of each HTTP request
    - Yields it to the route function (the route uses it to query/write)
    - Closes it automatically when the request finishes, even if there's an error

    FastAPI calls this automatically when a route has `db: Session = Depends(get_db)`.
    """
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()
