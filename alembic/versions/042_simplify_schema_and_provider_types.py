"""Simplify schema: drop obsolete benchmark/MDM/ratings tables & generalize provider_types.

Removes the ~25 tables from the retired LMArena/LiveBench/model-identity MDM/
legacy classifier subsystems (replaced by 3-mode Smart Routing in
``src/api/smart_routing.py``), removes the unused ``users``/``teams`` tables
(recreating ``audit_logs`` cleanly without dangling FKs), and relaxes the
4-vendor ``provider_types`` CHECK constraint so any lowercase provider type
slug (``openai``, ``anthropic``, ``openrouter``, ``ollama``, ``vllm``, etc.)
can be stored.

Revision ID: 042
Revises: 041
"""
from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision: str = "042"
down_revision: str = "041"
branch_labels = None
depends_on = None

# Child tables ordered before parent tables for clean DROP under FK checks.
_OBSOLETE_TABLES = (
    "arena_board_rows",
    "taxonomy_map",
    "arena_boards",
    "rating_poll_staging",
    "model_ratings",
    "rating_taxonomies",
    "intent_taxonomies",
    "mi_deployment_releases",
    "mi_deployments_new",
    "mi_deployments",
    "mi_endpoint_aliases",
    "mi_endpoints",
    "mi_aliases",
    "mi_model_names",
    "mi_identity_queue",
    "mi_polls",
    "mi_quants",
    "mi_releases",
    "mi_registry_versions",
    "mi_models",
    "mi_sources",
    "model_capabilities",
    "routing_judgments",
    "setup_state",
    "users",
    "teams",
)


def _raw_sqlite(conn) -> bool:
    try:
        import sqlite3
        return isinstance(conn, sqlite3.Connection)
    except Exception:  # noqa: BLE001
        return False


def _execute(conn, sql: str):
    if _raw_sqlite(conn):
        return conn.execute(sql)
    return conn.execute(sa.text(sql))


def _table_exists(conn, table: str) -> bool:
    row = _execute(
        conn,
        f"SELECT name FROM sqlite_master WHERE type='table' AND name='{table}'",
    ).fetchone()
    return row is not None


def upgrade(conn=None) -> None:
    """Drop obsolete tables, rebuild audit_logs without dead FKs, generalize provider_types."""
    conn = conn or op.get_bind()

    # 1. Recreate audit_logs cleanly without dangling REFERENCES users/teams.
    if _table_exists(conn, "audit_logs"):
        _execute(conn, """
            CREATE TABLE IF NOT EXISTS audit_logs_new (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                timestamp TEXT NOT NULL,
                user_id INTEGER,
                team_id INTEGER,
                action TEXT NOT NULL,
                detail TEXT,
                ip_address TEXT
            )
        """)
        _execute(conn, """
            INSERT INTO audit_logs_new (id, timestamp, user_id, team_id, action, detail, ip_address)
            SELECT id, timestamp, user_id, team_id, action, detail, ip_address FROM audit_logs
        """)
        _execute(conn, "DROP TABLE audit_logs")
        _execute(conn, "ALTER TABLE audit_logs_new RENAME TO audit_logs")

    # 2. Drop all obsolete benchmark / MDM / ratings / unused user-team tables.
    for tbl in _OBSOLETE_TABLES:
        _execute(conn, f"DROP TABLE IF EXISTS {tbl}")

    # 3. Generalize provider_types CHECK constraint so any non-empty slug is valid.
    if _table_exists(conn, "provider_types"):
        _execute(conn, """
            CREATE TABLE IF NOT EXISTS provider_types_new (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                provider VARCHAR NOT NULL UNIQUE,
                type VARCHAR NOT NULL,
                created_at VARCHAR NOT NULL,
                updated_at VARCHAR NOT NULL,
                CONSTRAINT ck_provider_types_type CHECK (length(trim(type)) > 0)
            )
        """)
        _execute(conn, """
            INSERT INTO provider_types_new (id, provider, type, created_at, updated_at)
            SELECT id, provider, type, created_at, updated_at FROM provider_types
        """)
        _execute(conn, "DROP TABLE provider_types")
        _execute(conn, "ALTER TABLE provider_types_new RENAME TO provider_types")
        _execute(
            conn,
            "CREATE UNIQUE INDEX IF NOT EXISTS ix_provider_types_provider ON provider_types (provider)",
        )


def downgrade(conn=None) -> None:
    """Irreversible simplification; keeps existing live data intact."""
    return None
