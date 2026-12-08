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
class EditionMutationReceipt:
    """Result of publishing, revoking, or rolling back an SOP edition."""

    operation: str
    edition_id: str
    version: int
    previous_version: int
    config_hash: str
    broadcast: InvalidationBroadcastReceipt
