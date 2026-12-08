"""Data contracts for SHA-256 hash-chained citation ledger and atomic JSON export."""

from __future__ import annotations

from dataclasses import dataclass, field


@dataclass(frozen=True)
class LedgerEntryRecord:
    """Single immutable maintenance checklist or refusal receipt in the hash chain."""

    seq_no: int
    entry_id: str
    edition_id: str
    config_hash: str
    tech_id: str
    role_level: str
    station_id: str
    query_digest: str
    decision_status: str
    reason_code: str
    cited_clauses: tuple[str, ...]
    checklist_lines: tuple[str, ...]
    recorded_at_utc: str
    prev_hash: str
    entry_hash: str

    def to_dict(self) -> dict[str, object]:
        return {
            "seq_no": self.seq_no,
            "entry_id": self.entry_id,
            "edition_id": self.edition_id,
            "config_hash": self.config_hash,
            "tech_id": self.tech_id,
            "role_level": self.role_level,
            "station_id": self.station_id,
            "query_digest": self.query_digest,
            "decision_status": self.decision_status,
            "reason_code": self.reason_code,
            "cited_clauses": list(self.cited_clauses),
            "checklist_lines": list(self.checklist_lines),
            "recorded_at_utc": self.recorded_at_utc,
            "prev_hash": self.prev_hash,
            "entry_hash": self.entry_hash,
        }


@dataclass(frozen=True)
class ChainVerifyResult:
    """Integrity verification outcome across all hash-chained ledger entries."""

    valid: bool
    checked_count: int
    broken_seq_no: int | None = None
    reason_code: str = "CHAIN_VALID"
    head_hash: str = ""


@dataclass(frozen=True)
class SnapshotExportReceipt:
    """Atomic JSON snapshot export receipt generated via os.replace."""

    target_path: str
    entry_count: int
    head_hash: str
    chain_valid: bool
    bytes_written: int
    config_hash: str = ""
    warnings: tuple[str, ...] = field(default_factory=tuple)
