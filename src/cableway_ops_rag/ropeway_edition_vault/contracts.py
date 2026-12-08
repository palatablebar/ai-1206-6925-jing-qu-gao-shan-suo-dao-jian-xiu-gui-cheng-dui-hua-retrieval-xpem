"""Data contracts for SQLite WAL optimistic-lock SOP edition management and invalidation."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


class StaleRevisionError(RuntimeError):
    """Raised when publish/revoke/rollback carries an outdated expected_version."""

    def __init__(self, expected_version: int, actual_version: int, active_edition_id: str) -> None:
        super().__init__(
            f"Stale revision conflict: expected version {expected_version}, "
            f"but active edition {active_edition_id} is at version {actual_version}"
        )
        self.expected_version = expected_version
        self.actual_version = actual_version
        self.active_edition_id = active_edition_id


class EditionPublishRejectedError(RuntimeError):
    """Raised when a new draft forms a revision cycle or overlapping ACL policy windows.

    Publishing fails atomically: the previous active edition and version are retained.
    """

    def __init__(
        self,
        reason_code: str,
        cycles: tuple[tuple[str, ...], ...] = (),
        window_overlaps: tuple[dict[str, Any], ...] = (),
        retained_edition_id: str = "",
        retained_version: int = 0,
    ) -> None:
        cycle_text = "; ".join(" -> ".join(path) for path in cycles) or "none"
        overlap_text = "; ".join(
            f"{item.get('subsystem', '')}:{item.get('window_a', '')}~{item.get('window_b', '')}"
            for item in window_overlaps
        ) or "none"
        super().__init__(
            f"Edition publish rejected ({reason_code}); retained {retained_edition_id} "
            f"v{retained_version}; cycles=[{cycle_text}]; window_overlaps=[{overlap_text}]"
        )
        self.reason_code = reason_code
        self.cycles = cycles
        self.window_overlaps = window_overlaps
        self.retained_edition_id = retained_edition_id
        self.retained_version = retained_version


@dataclass(frozen=True)
class InvalidationBroadcastReceipt:
    """Confirmation that downstream modules invalidated caches for new config_hash."""

    edition_id: str
    version: int
    config_hash: str
    reason: str
    targets_cleared: dict[str, int]


@dataclass(frozen=True)
class EditionSnapshot:
    """Materialized SOP edition loaded from SQLite WAL store."""

    edition_id: str
    version: int
    config_hash: str
    status: str
    issued_at_utc: str
    issued_by: str
    note: str
    clauses: tuple[dict[str, Any], ...]
    policy: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class QueryableClauseEntry:
    """Clause that remains retrievable after edition change, with adjudication basis."""

    clause_id: str
    title: str
    subsystem: str
    min_role: str
    topo_order: int
    basis_code: str
    basis_detail: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "clause_id": self.clause_id,
            "title": self.title,
            "subsystem": self.subsystem,
            "min_role": self.min_role,
            "topo_order": self.topo_order,
            "basis_code": self.basis_code,
            "basis_detail": self.basis_detail,
        }


@dataclass(frozen=True)
class ReceiptBlockedClause:
    """Clause excluded from retrieval after edition change, with blocking basis."""

    clause_id: str
    status: str
    reason_code: str
    basis_detail: str
    superseded_by: tuple[str, ...] = field(default_factory=tuple)

    def to_dict(self) -> dict[str, Any]:
        return {
            "clause_id": self.clause_id,
            "status": self.status,
            "reason_code": self.reason_code,
            "basis_detail": self.basis_detail,
            "superseded_by": list(self.superseded_by),
        }


@dataclass(frozen=True)
class CycleRecord:
    """Durable record of one adjudicated revision cycle; no member may be dropped."""

    scc_members: tuple[str, ...]
    cycle_path: tuple[str, ...]
    broken_edge: tuple[str, str]
    resolution_mode: str
    surviving_clause_id: str
    blocked_member_ids: tuple[str, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "scc_members": list(self.scc_members),
            "cycle_path": list(self.cycle_path),
            "broken_edge": list(self.broken_edge),
            "resolution_mode": self.resolution_mode,
            "surviving_clause_id": self.surviving_clause_id,
            "blocked_member_ids": list(self.blocked_member_ids),
        }


@dataclass(frozen=True)
class QueryableClauseReceipt:
    """Post-change receipt listing which clauses remain queryable and on what basis."""

    receipt_id: str
    edition_id: str
    version: int
    config_hash: str
    generated_at_utc: str
    adjudication_rule: str
    adjudication_detail: str
    queryable_clauses: tuple[QueryableClauseEntry, ...]
    blocked_clauses: tuple[ReceiptBlockedClause, ...]
    cycle_records: tuple[CycleRecord, ...]
    window_overlaps: tuple[dict[str, Any], ...] = field(default_factory=tuple)

    def to_dict(self) -> dict[str, Any]:
        return {
            "receipt_id": self.receipt_id,
            "edition_id": self.edition_id,
            "version": self.version,
            "config_hash": self.config_hash,
            "generated_at_utc": self.generated_at_utc,
            "adjudication_rule": self.adjudication_rule,
            "adjudication_detail": self.adjudication_detail,
            "queryable_clauses": [item.to_dict() for item in self.queryable_clauses],
            "blocked_clauses": [item.to_dict() for item in self.blocked_clauses],
            "cycle_records": [item.to_dict() for item in self.cycle_records],
            "window_overlaps": [dict(item) for item in self.window_overlaps],
        }


@dataclass(frozen=True)
class EditionMutationReceipt:
    """Result of publishing, revoking, or rolling back an SOP edition."""

    operation: str
    edition_id: str
    version: int
    previous_version: int
    config_hash: str
    broadcast: InvalidationBroadcastReceipt
    queryable_receipt: QueryableClauseReceipt | None = None
