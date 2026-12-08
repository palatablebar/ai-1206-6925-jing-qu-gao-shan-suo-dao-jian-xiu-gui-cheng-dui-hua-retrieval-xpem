"""Service managing SHA-256 hash-chained maintenance receipts and atomic JSON snapshots."""

from __future__ import annotations

import hashlib
import json
import os
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Sequence

from cableway_ops_rag.wal_storage import WalDatabase

from .contracts import ChainVerifyResult, LedgerEntryRecord, SnapshotExportReceipt

GENESIS_HASH = "0" * 64


def compute_entry_hash(
    entry_id: str,
    edition_id: str,
    config_hash: str,
    tech_id: str,
    role_level: str,
    station_id: str,
    query_digest: str,
    decision_status: str,
    reason_code: str,
    cited_clauses: Sequence[str],
    checklist_lines: Sequence[str],
    recorded_at_utc: str,
    prev_hash: str,
) -> str:
    """Compute canonical SHA-256 digest binding payload fields to prev_hash."""
    canonical = json.dumps(
        {
            "entry_id": entry_id,
            "edition_id": edition_id,
            "config_hash": config_hash,
            "tech_id": tech_id,
            "role_level": role_level,
            "station_id": station_id,
            "query_digest": query_digest,
            "decision_status": decision_status,
            "reason_code": reason_code,
            "cited_clauses": list(cited_clauses),
            "checklist_lines": list(checklist_lines),
            "recorded_at_utc": recorded_at_utc,
            "prev_hash": prev_hash,
        },
        sort_keys=True,
        ensure_ascii=False,
        separators=(",", ":"),
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


class CableCiteLedger:
    """Stores tamper-evident checklist audit entries in SQLite WAL with atomic export."""

    def __init__(self, db: WalDatabase) -> None:
        self.db = db
        self._active_config_hash: str = ""
        self._summary_cache: dict[str, list[LedgerEntryRecord]] = {}
        self.invalidation_log: list[dict[str, str]] = []

    def invalidate_edition(self, config_hash: str, edition_id: str = "", reason: str = "") -> int:
        """Purge cached ledger projections on edition change or revocation."""
        cleared = len(self._summary_cache)
        self._summary_cache.clear()
        self._active_config_hash = config_hash
        self.invalidation_log.append({
            "config_hash": config_hash,
            "edition_id": edition_id,
            "reason": reason,
            "cleared_entries": str(cleared),
        })
        return cleared

    def append_receipt(
        self,
        entry_id: str,
        edition_id: str,
        config_hash: str,
        tech_id: str,
        role_level: str,
        station_id: str,
        query_text: str,
        decision_status: str,
        reason_code: str,
        cited_clauses: Sequence[str],
        checklist_lines: Sequence[str],
        recorded_at_utc: str | None = None,
    ) -> LedgerEntryRecord:
        """Append a new hash-chained audit receipt under BEGIN IMMEDIATE serialization."""
        ts = recorded_at_utc or datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        q_digest = hashlib.sha256(query_text.encode("utf-8")).hexdigest()[:24]
        cited_tuple = tuple(str(c) for c in cited_clauses)
        lines_tuple = tuple(str(line) for line in checklist_lines)

        with self.db.connect() as conn:
            conn.execute("BEGIN IMMEDIATE;")
            try:
                tail = conn.execute(
                    "SELECT entry_hash FROM cite_ledger_entries ORDER BY seq_no DESC LIMIT 1"
                ).fetchone()
                prev_hash = str(tail["entry_hash"]) if tail is not None else GENESIS_HASH
                entry_hash = compute_entry_hash(
                    entry_id=entry_id,
                    edition_id=edition_id,
                    config_hash=config_hash,
                    tech_id=tech_id,
                    role_level=role_level,
                    station_id=station_id,
                    query_digest=q_digest,
                    decision_status=decision_status,
                    reason_code=reason_code,
                    cited_clauses=cited_tuple,
                    checklist_lines=lines_tuple,
                    recorded_at_utc=ts,
                    prev_hash=prev_hash,
                )
                cursor = conn.execute(
                    """
                    INSERT INTO cite_ledger_entries (
                        entry_id, edition_id, config_hash, tech_id, role_level,
                        station_id, query_digest, decision_status, reason_code,
                        cited_clauses_json, checklist_json, recorded_at_utc,
                        prev_hash, entry_hash
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        entry_id,
                        edition_id,
                        config_hash,
                        tech_id,
                        role_level,
                        station_id,
                        q_digest,
                        decision_status,
                        reason_code,
                        json.dumps(list(cited_tuple), ensure_ascii=False),
                        json.dumps(list(lines_tuple), ensure_ascii=False),
                        ts,
                        prev_hash,
                        entry_hash,
                    ),
                )
                seq_no = int(cursor.lastrowid)
                conn.execute("COMMIT;")
            except Exception:
                conn.execute("ROLLBACK;")
                raise

        self._summary_cache.clear()
        return LedgerEntryRecord(
            seq_no=seq_no,
            entry_id=entry_id,
            edition_id=edition_id,
            config_hash=config_hash,
            tech_id=tech_id,
            role_level=role_level,
            station_id=station_id,
            query_digest=q_digest,
            decision_status=decision_status,
            reason_code=reason_code,
            cited_clauses=cited_tuple,
            checklist_lines=lines_tuple,
            recorded_at_utc=ts,
            prev_hash=prev_hash,
            entry_hash=entry_hash,
        )

    def list_entries(self, limit: int = 100) -> list[LedgerEntryRecord]:
        """Load ledger entries ordered by sequence number."""
        cache_key = f"limit:{limit}"
        if cache_key in self._summary_cache:
            return list(self._summary_cache[cache_key])
        with self.db.connect() as conn:
            rows = conn.execute(
                "SELECT * FROM cite_ledger_entries ORDER BY seq_no ASC LIMIT ?",
                (limit,),
            ).fetchall()
        records = [
            LedgerEntryRecord(
                seq_no=int(r["seq_no"]),
                entry_id=str(r["entry_id"]),
                edition_id=str(r["edition_id"]),
                config_hash=str(r["config_hash"]),
                tech_id=str(r["tech_id"]),
                role_level=str(r["role_level"]),
                station_id=str(r["station_id"]),
                query_digest=str(r["query_digest"]),
                decision_status=str(r["decision_status"]),
                reason_code=str(r["reason_code"]),
                cited_clauses=tuple(json.loads(r["cited_clauses_json"])),
                checklist_lines=tuple(json.loads(r["checklist_json"])),
                recorded_at_utc=str(r["recorded_at_utc"]),
                prev_hash=str(r["prev_hash"]),
                entry_hash=str(r["entry_hash"]),
            )
            for r in rows
        ]
        self._summary_cache[cache_key] = records
        return list(records)

    def verify_chain(self) -> ChainVerifyResult:
        """Recompute SHA-256 hash chain from genesis to detect payload tampering or broken links."""
        entries = self.list_entries(limit=100000)
        expected_prev = GENESIS_HASH
        head_hash = GENESIS_HASH
        for rec in entries:
            if rec.prev_hash != expected_prev:
                return ChainVerifyResult(
                    valid=False,
                    checked_count=rec.seq_no,
                    broken_seq_no=rec.seq_no,
                    reason_code="BROKEN_PREV_HASH_LINK",
                    head_hash=head_hash,
                )
            recomputed = compute_entry_hash(
                entry_id=rec.entry_id,
                edition_id=rec.edition_id,
                config_hash=rec.config_hash,
                tech_id=rec.tech_id,
                role_level=rec.role_level,
                station_id=rec.station_id,
                query_digest=rec.query_digest,
                decision_status=rec.decision_status,
                reason_code=rec.reason_code,
                cited_clauses=rec.cited_clauses,
                checklist_lines=rec.checklist_lines,
                recorded_at_utc=rec.recorded_at_utc,
                prev_hash=rec.prev_hash,
            )
            if recomputed != rec.entry_hash:
                return ChainVerifyResult(
                    valid=False,
                    checked_count=rec.seq_no,
                    broken_seq_no=rec.seq_no,
                    reason_code="ENTRY_HASH_MISMATCH",
                    head_hash=head_hash,
                )
            expected_prev = rec.entry_hash
            head_hash = rec.entry_hash

        return ChainVerifyResult(
            valid=True,
            checked_count=len(entries),
            broken_seq_no=None,
            reason_code="CHAIN_VALID",
            head_hash=head_hash,
        )

    def export_snapshot(self, target_path: str | Path) -> SnapshotExportReceipt:
        """Atomically persist full ledger snapshot JSON via temp file + fsync + os.replace."""
        target = Path(target_path)
        target.parent.mkdir(parents=True, exist_ok=True)
        entries = self.list_entries(limit=100000)
        chain_check = self.verify_chain()
        payload = {
            "exported_at_utc": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "active_config_hash": self._active_config_hash,
            "chain_valid": chain_check.valid,
            "head_hash": chain_check.head_hash,
            "entry_count": len(entries),
            "entries": [item.to_dict() for item in entries],
        }
        encoded = json.dumps(payload, indent=2, ensure_ascii=False).encode("utf-8")

        fd, tmp_name = tempfile.mkstemp(
            prefix=".ledger_tmp_",
            suffix=".json",
            dir=str(target.parent),
        )
        try:
            with os.fdopen(fd, "wb") as handle:
                handle.write(encoded)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(tmp_name, target)
        except Exception:
            if os.path.exists(tmp_name):
                os.unlink(tmp_name)
            raise

        return SnapshotExportReceipt(
            target_path=str(target),
            entry_count=len(entries),
            head_hash=chain_check.head_hash,
            chain_valid=chain_check.valid,
            bytes_written=len(encoded),
            config_hash=self._active_config_hash,
        )
