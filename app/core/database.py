from typing import Generator
from sqlalchemy import create_engine, event
from sqlalchemy.orm import sessionmaker, declarative_base
from app.config import settings

# Engine configuration
connect_args = {}
if settings.DATABASE_URL.startswith("sqlite"):
    connect_args["check_same_thread"] = False

# Pool tuning only applies to server-style databases (PostgreSQL);
# SQLite uses file locking where pooling limits are meaningless/harmful.
pool_kwargs = {}
if not settings.DATABASE_URL.startswith("sqlite"):
    pool_kwargs = {"pool_size": 5, "max_overflow": 10, "pool_recycle": 300}
    # Pin every session to UTC: the app stores naive-UTC datetimes, and
    # timestamptz->timestamp casts (and aware-param comparisons) otherwise
    # shift by the server's TZ offset (e.g. Neon hosts are UTC, but a local
    # cluster initialized with TZ=IST is not).
    connect_args["options"] = "-c timezone=UTC"

engine = create_engine(
    settings.DATABASE_URL,
    connect_args=connect_args,
    pool_pre_ping=True,
    **pool_kwargs
)

# Enable SQLite hardening PRAGMAs on every new connection.
# - busy_timeout=5000     : wait up to 5s on a locked DB instead of erroring
#                           (must run before anything that can hit a lock)
# - journal_mode=WAL      : concurrent readers + single writer
# - synchronous=NORMAL    : safe with WAL, faster fsync
# - foreign_keys=ON       : FK declarations become runtime guarantees
def _set_sqlite_pragma(dbapi_connection, connection_record):
    """Module-level connect-listener body so other engines can reuse it."""
    cursor = dbapi_connection.cursor()
    cursor.execute("PRAGMA busy_timeout=5000")
    cursor.execute("PRAGMA journal_mode=WAL")
    cursor.execute("PRAGMA synchronous=NORMAL")
    cursor.execute("PRAGMA foreign_keys=ON")
    cursor.close()


def register_sqlite_pragmas(target_engine) -> None:
    """Attach the SQLite PRAGMA connect-listener to any engine, idempotently."""
    if not event.contains(target_engine, "connect", _set_sqlite_pragma):
        event.listen(target_engine, "connect", _set_sqlite_pragma)


if settings.DATABASE_URL.startswith("sqlite"):
    register_sqlite_pragmas(engine)

SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)

Base = declarative_base()


def get_db() -> Generator:
    """Dependency that yields a database session and closes it afterwards."""
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()