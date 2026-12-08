"""Data contracts for pre-retrieval certified technician ACL pruning."""

from __future__ import annotations

from dataclasses import dataclass, field

ROLE_RANK: dict[str, int] = {
    "JUNIOR_TECH": 1,
    "INTERMEDIATE_TECH": 2,
    "SENIOR_TECH": 3,
    "SAFETY_DIRECTOR": 4,
}


@dataclass(frozen=True)
class TechnicianCredential:
    """Certified ropeway maintenance technician credential and endorsement scope."""

    tech_id: str
    name: str
    cert_no: str
    role_level: str
    endorsed_stations: tuple[str, ...]
    endorsed_subsystems: tuple[str, ...]
    valid_from: str
    valid_until: str
    suspended: bool = False


@dataclass(frozen=True)
class PolicyWindow:
    """Time-bounded ACL policy window controlling subsystem minimum role."""

    window_id: str
    subsystem: str
    min_role: str
    effective_from: str
    effective_until: str


@dataclass(frozen=True)
class WindowOverlapDiagnostic:
    """Overlap conflict detected between two active policy windows on same subsystem."""

    subsystem: str
    window_a: str
    window_b: str
    overlap_start_epoch: float
    overlap_end_epoch: float
    reason_code: str = "ACL_POLICY_WINDOW_OVERLAP"


@dataclass(frozen=True)
class AclDecision:
    """Per-clause pre-retrieval ACL evaluation outcome."""

    clause_id: str
    allowed: bool
    reason_code: str
    required_role: str
    technician_role: str
    station_matched: bool
    subsystem_matched: bool


@dataclass(frozen=True)
class AclPruneResult:
    """Pre-retrieval ACL pruning result ensuring zero unauthorized candidate leakage."""

    edition_id: str
    config_hash: str
    query_time_epoch: float
    credential_valid: bool
    credential_status_code: str
    eligible_clause_ids: tuple[str, ...]
    denied_decisions: tuple[AclDecision, ...]
    window_overlaps: tuple[WindowOverlapDiagnostic, ...] = field(default_factory=tuple)
    cache_hit: bool = False
