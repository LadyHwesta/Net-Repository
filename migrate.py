"""
Schema migration for Net Repository.

This file is the single source of truth for all schema changes made after the
initial CREATE TABLE run.  Each entry in MIGRATIONS is an idempotent SQL
statement (uses IF NOT EXISTS / IF EXISTS / DO $$ … $$ guards as appropriate).

Fresh installs: no action needed — init_db() in database.py creates the full
current schema via SQLAlchemy metadata.

Upgrading an existing install:
    python3 migrate.py
or automatically via deploy.sh.

Rules:
  - Never edit or remove a completed migration — append new ones only.
  - Every statement must be safe to re-run (idempotent).
  - After adding a column to models.py, add the corresponding ALTER TABLE here.
"""

import os
import sys
from dotenv import load_dotenv
from sqlalchemy import create_engine, text

load_dotenv()

DATABASE_URL = os.getenv("DATABASE_URL", "postgresql://netrepo:changeme@localhost/netrepo")

# ---------------------------------------------------------------------------
# Append new migrations here.  Keep them in chronological order.
# Each entry is a (description, sql) tuple.
# ---------------------------------------------------------------------------
MIGRATIONS = [
    (
        "Add net session stats columns to nets (2026-08-20)",
        "ALTER TABLE nets ADD COLUMN IF NOT EXISTS session_count INTEGER NOT NULL DEFAULT 0;",
    ),
    (
        "Add total_checkins column to nets (2026-08-20)",
        "ALTER TABLE nets ADD COLUMN IF NOT EXISTS total_checkins INTEGER NOT NULL DEFAULT 0;",
    ),
    (
        "Add last_session_at column to nets (2026-08-20)",
        "ALTER TABLE nets ADD COLUMN IF NOT EXISTS last_session_at TIMESTAMPTZ;",
    ),
    (
        "Add netcontrol_online_claimed column to nets (2026-08-26)",
        "ALTER TABLE nets ADD COLUMN IF NOT EXISTS netcontrol_online_claimed BOOLEAN NOT NULL DEFAULT false;",
    ),
    (
        "Add is_netcontrol_online column to nets (2026-08-26)",
        "ALTER TABLE nets ADD COLUMN IF NOT EXISTS is_netcontrol_online BOOLEAN NOT NULL DEFAULT false;",
    ),
    (
        "Rename historical source value ham_net_tracker -> netcontrol_online (2026-08-26)",
        "UPDATE nets SET source = 'netcontrol_online' WHERE source = 'ham_net_tracker';",
    ),
]
# ---------------------------------------------------------------------------


def run_migrations():
    engine = create_engine(DATABASE_URL)
    with engine.connect() as conn:
        for description, sql in MIGRATIONS:
            print(f"  → {description}")
            conn.execute(text(sql))
            conn.commit()
    print("Migrations complete.")


if __name__ == "__main__":
    print("Running Net Repository migrations…")
    run_migrations()
