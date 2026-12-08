"""SQLite WAL persistence primitives for alpine cableway SOP editions and ledger."""

from __future__ import annotations

import json
import sqlite3
from contextlib import closing
from pathlib import Path
from typing import Any


class WalDatabase:
    """Manages SQLite connections in WAL mode with immediate-lock transaction helpers."""

    def __init__(self, db_path: str | Path) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._init_schema()

    def connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.db_path), timeout=10.0, isolation_level=None)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("PRAGMA synchronous=NORMAL;")
        conn.execute("PRAGMA foreign_keys=ON;")
        return conn

    def _init_schema(self) -> None:
        ddl_statements = (
            """
            CREATE TABLE IF NOT EXISTS sop_editions (
                edition_id TEXT PRIMARY KEY,
                version INTEGER NOT NULL,
                config_hash TEXT NOT NULL,
                status TEXT NOT NULL,
                issued_at_utc TEXT NOT NULL,
                issued_by TEXT NOT NULL,
                note TEXT NOT NULL,
                clauses_json TEXT NOT NULL,
                policy_json TEXT NOT NULL,
                created_at_utc TEXT NOT NULL
            );
            """,
            """
            CREATE TABLE IF NOT EXISTS sop_active_pointer (
                pointer_id INTEGER PRIMARY KEY CHECK (pointer_id = 1),
                active_edition_id TEXT NOT NULL,
                active_version INTEGER NOT NULL,
                config_hash TEXT NOT NULL,
                updated_at_utc TEXT NOT NULL
            );
            """,
            """
            CREATE TABLE IF NOT EXISTS sop_invalidation_events (
                event_id INTEGER PRIMARY KEY AUTOINCREMENT,
                edition_id TEXT NOT NULL,
                version INTEGER NOT NULL,
                config_hash TEXT NOT NULL,
                reason TEXT NOT NULL,
                targets_json TEXT NOT NULL,
                emitted_at_utc TEXT NOT NULL
            );
            """,
            """
            CREATE TABLE IF NOT EXISTS sop_edition_receipts (
                receipt_id TEXT PRIMARY KEY,
                edition_id TEXT NOT NULL,
                version INTEGER NOT NULL,
                config_hash TEXT NOT NULL,
                receipt_json TEXT NOT NULL,
                created_at_utc TEXT NOT NULL
            );
            """,
            """
            CREATE TABLE IF NOT EXISTS cite_ledger_entries (
                seq_no INTEGER PRIMARY KEY AUTOINCREMENT,
                entry_id TEXT NOT NULL UNIQUE,
                edition_id TEXT NOT NULL,
                config_hash TEXT NOT NULL,
                tech_id TEXT NOT NULL,
                role_level TEXT NOT NULL,
                station_id TEXT NOT NULL,
                query_digest TEXT NOT NULL,
                decision_status TEXT NOT NULL,
                reason_code TEXT NOT NULL,
                cited_clauses_json TEXT NOT NULL,
                checklist_json TEXT NOT NULL,
                recorded_at_utc TEXT NOT NULL,
                prev_hash TEXT NOT NULL,
                entry_hash TEXT NOT NULL
            );
            """,
        )
        with closing(self.connect()) as conn:
            conn.execute("BEGIN IMMEDIATE;")
            try:
                for stmt in ddl_statements:
                    conn.execute(stmt)
                conn.execute("COMMIT;")
            except Exception:
                conn.execute("ROLLBACK;")
                raise

    def fetch_active_pointer(self) -> dict[str, Any] | None:
        with self.connect() as conn:
            row = conn.execute(
                "SELECT active_edition_id, active_version, config_hash, updated_at_utc "
                "FROM sop_active_pointer WHERE pointer_id = 1"
            ).fetchone()
            return dict(row) if row is not None else None

    def fetch_edition(self, edition_id: str) -> dict[str, Any] | None:
        with self.connect() as conn:
            row = conn.execute(
                "SELECT * FROM sop_editions WHERE edition_id = ?",
                (edition_id,),
            ).fetchone()
            if row is None:
                return None
            item = dict(row)
            item["clauses"] = json.loads(item.pop("clauses_json"))
            item["policy"] = json.loads(item.pop("policy_json"))
            return item

    def list_editions(self) -> list[dict[str, Any]]:
        with self.connect() as conn:
            rows = conn.execute(
                "SELECT edition_id, version, config_hash, status, issued_at_utc, issued_by, note "
                "FROM sop_editions ORDER BY version ASC"
            ).fetchall()
            return [dict(r) for r in rows]

    def list_invalidation_events(self) -> list[dict[str, Any]]:
        with self.connect() as conn:
            rows = conn.execute(
                "SELECT event_id, edition_id, version, config_hash, reason, targets_json, emitted_at_utc "
                "FROM sop_invalidation_events ORDER BY event_id ASC"
            ).fetchall()
            out: list[dict[str, Any]] = []
            for r in rows:
                d = dict(r)
                d["targets"] = json.loads(d.pop("targets_json"))
                out.append(d)
            return out

    def fetch_latest_edition_receipt(self) -> dict[str, Any] | None:
        """Return the most recently persisted queryable-clause receipt, if any."""
        with self.connect() as conn:
            row = conn.execute(
                "SELECT receipt_id, edition_id, version, config_hash, receipt_json, created_at_utc "
                "FROM sop_edition_receipts ORDER BY created_at_utc DESC, version DESC LIMIT 1"
            ).fetchone()
            if row is None:
                return None
            item = dict(row)
            item["receipt"] = json.loads(item.pop("receipt_json"))
            return item

    def list_edition_receipts(self) -> list[dict[str, Any]]:
        """List all persisted queryable-clause receipts in version order."""
        with self.connect() as conn:
            rows = conn.execute(
                "SELECT receipt_id, edition_id, version, config_hash, receipt_json, created_at_utc "
                "FROM sop_edition_receipts ORDER BY version ASC, created_at_utc ASC"
            ).fetchall()
            out: list[dict[str, Any]] = []
            for r in rows:
                d = dict(r)
                d["receipt"] = json.loads(d.pop("receipt_json"))
                out.append(d)
            return out
