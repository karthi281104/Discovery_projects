from sqlalchemy import create_engine, event, text
from sqlalchemy.engine import Engine

from app.core.config import settings

is_sqlite = settings.database_url.startswith("sqlite")
connect_args = {"check_same_thread": False, "timeout": 30} if is_sqlite else {}
engine: Engine = create_engine(settings.database_url, pool_pre_ping=True, connect_args=connect_args)

if is_sqlite:
    @event.listens_for(engine, "connect")
    def _set_sqlite_pragma(dbapi_connection, _connection_record):
        cursor = dbapi_connection.cursor()
        cursor.execute("PRAGMA journal_mode=WAL")
        cursor.execute("PRAGMA busy_timeout=30000")
        cursor.execute("PRAGMA synchronous=NORMAL")
        cursor.close()


def check_database_connection() -> bool:
    """Return True when the configured database accepts a simple query."""
    with engine.connect() as connection:
        connection.execute(text("SELECT 1"))
    return True

