"""Data contracts for cableway SOP revision graph cycle detection and status blocking."""

from __future__ import annotations

from dataclasses import dataclass, field


class RevisionCycleError(ValueError):
    """Raised when strict revision resolution encounters a cyclic SOP dependency."""

    def __init__(self, message: str, cycles: tuple[tuple[str, ...], ...]) -> None:
        super().__init__(message)
        self.cycles = cycles


@dataclass(frozen=True)
class CycleDiagnostic:
    """Strongly connected component or self-loop detected in SOP revision links."""

    scc_members: tuple[str, ...]
    cycle_path: tuple[str, ...]
    broken_edge: tuple[str, str]
    resolution_mode: str


@dataclass(frozen=True)
class BlockedClauseRecord:
    """Clause excluded from retrieval due to revocation, supersession, or cycle quarantine."""

    clause_id: str
    status: str
    reason_code: str
    superseded_by: tuple[str, ...] = field(default_factory=tuple)


@dataclass(frozen=True)
class ResolvedClauseNode:
    """Active canonical SOP clause surviving DAG resolution and revocation filtering."""

    clause_id: str
    title: str
    subsystem: str
    min_role: str
    lineage: tuple[str, ...]
    topo_order: int


@dataclass(frozen=True)
class RevisionResolutionResult:
    """Complete outcome of revision graph SCC elimination and active-clause isolation."""

    edition_id: str
    config_hash: str
    is_dag_clean: bool
    active_clause_ids: tuple[str, ...]
    active_nodes: tuple[ResolvedClauseNode, ...]
    blocked_clauses: tuple[BlockedClauseRecord, ...]
    cycle_diagnostics: tuple[CycleDiagnostic, ...]
    topological_order: tuple[str, ...]
    cache_hit: bool = False
