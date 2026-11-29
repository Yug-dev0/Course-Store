#!/usr/bin/env python3
"""
SQLite to PostgreSQL Data Migration Script

Extracts all data from SQLite database and inserts into PostgreSQL.
Handles data type conversions, foreign key ordering, and transaction safety.

Usage:
    python scripts/migrate_data_sqlite_to_postgres.py

For a fresh portfolio deployment with no real user data to preserve, prefer:
    DATABASE_URL=postgresql+psycopg://... python -m scripts.seed_data --yes
    DATABASE_URL=postgresql+psycopg://... python -m scripts.seed_paths
which properly dual-writes products to Chroma/BM25 via create_product().
This script is the generic SQLite→Postgres table-dump path for environments
where existing user data must be preserved.
"""

import sqlite3
import sys
from datetime import datetime
from pathlib import Path
from typing import Dict, List, Any

# Add project root to path
ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from sqlalchemy import create_engine, text
from sqlalchemy.orm import sessionmaker
from sqlalchemy.exc import IntegrityError
from app.core.database import Base
from app.models.user import User
from app.models.product import Product
from app.models.event import Event
from app.models.recommendation import Recommendation
from app.models.agent_run import AgentRun
from app.models.wishlist import WishlistItem
from app.models.anonymous_session import AnonymousSession
from app.models.user_profile import UserProfile
from app.models.path import Path, PathStep
from app.models.purchase import Purchase

# Configuration
SQLITE_DB_PATH = ROOT / "coursestore.db"
POSTGRES_URL = os.getenv(
    "DATABASE_URL",
    "postgresql+psycopg://aura:aura_dev_password@localhost:5434/aura_coursestore",
)
if POSTGRES_URL.startswith("sqlite"):
    POSTGRES_URL = "postgresql+psycopg://aura:aura_dev_password@localhost:5434/aura_coursestore"

# Table migration order (respects foreign key dependencies)
TABLE_ORDER = [
    "users",
    "products",
    "anonymous_sessions",
    "user_profiles",
    "events",
    "wishlist_items",
    "agent_runs",
    "recommendations",
    "paths",
    "path_steps",
    "purchases",
]

def get_sqlite_connection() -> sqlite3.Connection:
    """Get SQLite connection with row factory."""
    if not SQLITE_DB_PATH.exists():
        print(f"ERROR: SQLite database not found at {SQLITE_DB_PATH}")
        sys.exit(1)

    conn = sqlite3.connect(str(SQLITE_DB_PATH))
    conn.row_factory = sqlite3.Row
    return conn

def get_postgres_engine():
    """Create PostgreSQL engine."""
    return create_engine(POSTGRES_URL, echo=False)

def get_table_data(sqlite_conn: sqlite3.Connection, table_name: str) -> List[Dict[str, Any]]:
    """Extract all rows from a SQLite table."""
    try:
        cursor = sqlite_conn.execute(f"SELECT * FROM {table_name}")
        rows = [dict(row) for row in cursor.fetchall()]
        print(f"  Extracted {len(rows)} rows from {table_name}")
        return rows
    except sqlite3.OperationalError as e:
        print(f"  WARNING: Table {table_name} not found or error: {e}")
        return []

def convert_value(value: Any, column_type: str) -> Any:
    """Convert SQLite values to PostgreSQL-compatible types."""
    if value is None:
        return None

    # Handle datetime strings
    if column_type in ("created_at", "purchased_at", "last_seen_at", "password_changed_at", "lease_until"):
        if isinstance(value, str):
            try:
                # SQLite stores datetimes as ISO strings
                return datetime.fromisoformat(value.replace('Z', '+00:00'))
            except (ValueError, AttributeError):
                return None
        return value

    # Handle boolean values (SQLite stores as 0/1)
    if column_type in ("is_admin", "is_active", "is_popular", "is_trending", "digest_emails_enabled"):
        return bool(value) if value is not None else None

    # Handle JSON fields (SQLite stores as strings)
    if column_type in ("payload_json", "metadata_json", "product_ids_json", "skills_taught",
                       "tags", "prerequisites", "breakdown", "candidate_scores_json"):
        if isinstance(value, str):
            try:
                import json
                return json.loads(value)
            except (json.JSONDecodeError, TypeError):
                return {}
        return value

    return value

def insert_data_postgres(pg_session, model_class, rows: List[Dict[str, Any]], table_name: str):
    """Insert rows into PostgreSQL with error handling."""
    inserted = 0
    skipped = 0

    for row_data in rows:
        try:
            obj = model_class()
            column_names = [c.name for c in model_class.__table__.columns]
            for col_name in column_names:
                if col_name in row_data:
                    value = convert_value(row_data[col_name], col_name)
                    setattr(obj, col_name, value)
            pg_session.add(obj)
            pg_session.flush()
            inserted += 1
        except IntegrityError as e:
            pg_session.rollback()
            skipped += 1
            print(f"    Skipped row in {table_name} due to integrity error: {e}")
            continue
        except Exception as e:
            pg_session.rollback()
            skipped += 1
            print(f"    Error inserting row in {table_name}: {e}")
            continue

    pg_session.commit()
    return inserted, skipped

def migrate_table(sqlite_conn, pg_session, table_name, model_class):
    """Migrate a single table from SQLite to PostgreSQL."""
    print(f"\nMigrating table: {table_name}")
    rows = get_table_data(sqlite_conn, table_name)
    if not rows:
        print(f"  No data to migrate for {table_name}")
        return 0, 0
    inserted, skipped = insert_data_postgres(pg_session, model_class, rows, table_name)
    print(f"  Inserted: {inserted}, Skipped: {skipped}")
    return inserted, skipped

def reset_sequences(pg_session):
    """Reset PostgreSQL sequences to max ID + 1 for all tables."""
    print("\nResetting PostgreSQL sequences...")
    sequence_mappings = {
        "users": "users_id_seq",
        "products": "products_id_seq",
        "events": "events_id_seq",
        "recommendations": "recommendations_id_seq",
        "agent_runs": "agent_runs_id_seq",
        "wishlist_items": "wishlist_items_id_seq",
        "anonymous_sessions": "anonymous_sessions_id_seq",
        "user_profiles": "user_profiles_id_seq",
        "paths": "paths_id_seq",
        "path_steps": "path_steps_id_seq",
        "purchases": "purchases_id_seq",
    }
    for table_name, seq_name in sequence_mappings.items():
        try:
            result = pg_session.execute(text(f"SELECT MAX(id) FROM {table_name}"))
            max_id = result.scalar() or 0
            new_val = max_id + 1
            pg_session.execute(text(f"ALTER SEQUENCE {seq_name} RESTART WITH {new_val}"))
            print(f"  Reset {seq_name} to {new_val}")
        except Exception as e:
            print(f"  WARNING: Could not reset sequence {seq_name}: {e}")
    pg_session.commit()

def main():
    print("=" * 70)
    print("SQLite to PostgreSQL Data Migration")
    print("=" * 70)
    print("\n1. Connecting to SQLite database...")
    sqlite_conn = get_sqlite_connection()
    print(f"   Connected to {SQLITE_DB_PATH}")
    print("\n2. Connecting to PostgreSQL...")
    engine = get_postgres_engine()
    SessionLocal = sessionmaker(bind=engine)
    pg_session = SessionLocal()
    print("   Connected to PostgreSQL")
    model_mapping = {
        "users": User, "products": Product, "events": Event,
        "recommendations": Recommendation, "agent_runs": AgentRun,
        "wishlist_items": WishlistItem, "anonymous_sessions": AnonymousSession,
        "user_profiles": UserProfile, "paths": Path, "path_steps": PathStep,
        "purchases": Purchase,
    }
    print("\n3. Migrating tables...")
    total_inserted = 0
    total_skipped = 0
    for table_name in TABLE_ORDER:
        if table_name not in model_mapping:
            print(f"\n  WARNING: No model mapping for {table_name}, skipping")
            continue
        inserted, skipped = migrate_table(sqlite_conn, pg_session, table_name, model_mapping[table_name])
        total_inserted += inserted
        total_skipped += skipped
    reset_sequences(pg_session)
    sqlite_conn.close()
    pg_session.close()
    engine.dispose()
    print("\n" + "=" * 70)
    print("Migration Complete!")
    print("=" * 70)
    print(f"Total rows inserted: {total_inserted}")
    print(f"Total rows skipped: {total_skipped}")
    print("=" * 70)

if __name__ == "__main__":
    main()
