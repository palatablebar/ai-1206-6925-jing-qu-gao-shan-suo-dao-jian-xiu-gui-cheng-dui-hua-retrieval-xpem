"""Service implementing Tarjan SCC cycle breaking into DAG and strict revoked-clause blocking."""

from __future__ import annotations

import hashlib
import json
from collections import deque
from typing import Any, Mapping, Sequence

from .contracts import (
    BlockedClauseRecord,
    CycleDiagnostic,
    ResolvedClauseNode,
    RevisionCycleError,
    RevisionResolutionResult,
)


def tarjan_scc(nodes: Sequence[str], adjacency: Mapping[str, Sequence[str]]) -> list[list[str]]:
    """Compute strongly connected components using iterative Tarjan algorithm."""
    index_counter = 0
    indices: dict[str, int] = {}
    lowlink: dict[str, int] = {}
    on_stack: set[str] = set()
    tarjan_stack: list[str] = []
    sccs: list[list[str]] = []

    for start in sorted(nodes):
        if start in indices:
            continue
        call_stack: list[tuple[str, int]] = [(start, 0)]
        indices[start] = lowlink[start] = index_counter
        index_counter += 1
        tarjan_stack.append(start)
        on_stack.add(start)

        while call_stack:
            node, nbr_idx = call_stack[-1]
            neighbors = sorted(adjacency.get(node, ()))
            if nbr_idx < len(neighbors):
                call_stack[-1] = (node, nbr_idx + 1)
                nxt = neighbors[nbr_idx]
                if nxt not in indices:
                    indices[nxt] = lowlink[nxt] = index_counter
                    index_counter += 1
                    tarjan_stack.append(nxt)
                    on_stack.add(nxt)
                    call_stack.append((nxt, 0))
                elif nxt in on_stack:
                    if indices[nxt] < lowlink[node]:
                        lowlink[node] = indices[nxt]
            else:
                call_stack.pop()
                if call_stack:
                    parent = call_stack[-1][0]
                    if lowlink[node] < lowlink[parent]:
                        lowlink[parent] = lowlink[node]
                if lowlink[node] == indices[node]:
                    comp: list[str] = []
                    while True:
                        member = tarjan_stack.pop()
                        on_stack.remove(member)
                        comp.append(member)
                        if member == node:
                            break
                    sccs.append(sorted(comp))
    return sccs


def _extract_cycle_path(members: Sequence[str], adjacency: Mapping[str, Sequence[str]]) -> tuple[str, ...]:
    member_set = set(members)
    if len(members) == 1:
        only = members[0]
        if only in adjacency.get(only, ()):
            return (only, only)
        return (only,)

    start = sorted(members)[0]
    queue: deque[list[str]] = deque([[start]])
    visited_states: set[str] = set()
    while queue:
        path = queue.popleft()
        tail = path[-1]
        for nxt in sorted(adjacency.get(tail, ())):
            if nxt not in member_set:
                continue
            if nxt == start and len(path) >= 2:
                return tuple(path + [start])
            if nxt not in path and nxt not in visited_states:
                visited_states.add(nxt)
                queue.append(path + [nxt])
    return tuple(sorted(members) + [sorted(members)[0]])


class RopewayRevResolver:
    """Resolves SOP revision graphs into a clean DAG and blocks revoked or superseded clauses."""

    def __init__(self) -> None:
        self._active_config_hash: str = ""
        self._cache: dict[tuple[str, str, bool, str], RevisionResolutionResult] = {}
        self.invalidation_log: list[dict[str, str]] = []

    def invalidate_edition(self, config_hash: str, edition_id: str = "", reason: str = "") -> int:
        """Clear revision resolution cache whenever edition config_hash changes."""
        cleared = len(self._cache)
        self._cache.clear()
        self._active_config_hash = config_hash
        self.invalidation_log.append({
            "config_hash": config_hash,
            "edition_id": edition_id,
            "reason": reason,
            "cleared_entries": str(cleared),
        })
        return cleared

    @staticmethod
    def _clauses_digest(clauses: Sequence[Mapping[str, Any]]) -> str:
        payload = json.dumps(
            [
                {
                    "id": c.get("clause_id", ""),
                    "status": c.get("status", "ACTIVE"),
                    "supersedes": sorted(str(s) for s in c.get("supersedes", ())),
                    "updated": c.get("updated_at_utc", ""),
                }
                for c in clauses
            ],
            sort_keys=True,
            ensure_ascii=False,
        )
        return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:16]

    def resolve_revisions(
        self,
        clauses: Sequence[Mapping[str, Any]],
        edition_id: str,
        config_hash: str,
        strict_cycles: bool = False,
    ) -> RevisionResolutionResult:
        """Detect cycles via Tarjan SCC, break or reject them, and filter revoked/superseded clauses."""
        if self._active_config_hash and self._active_config_hash != config_hash:
            self.invalidate_edition(config_hash, edition_id=edition_id, reason="CONFIG_HASH_MISMATCH")
        self._active_config_hash = config_hash

        digest = self._clauses_digest(clauses)
        cache_key = (config_hash, edition_id, strict_cycles, digest)
        cached = self._cache.get(cache_key)
        if cached is not None:
            return RevisionResolutionResult(
                edition_id=cached.edition_id,
                config_hash=cached.config_hash,
                is_dag_clean=cached.is_dag_clean,
                active_clause_ids=cached.active_clause_ids,
                active_nodes=cached.active_nodes,
                blocked_clauses=cached.blocked_clauses,
                cycle_diagnostics=cached.cycle_diagnostics,
                topological_order=cached.topological_order,
                cache_hit=True,
            )

        by_id: dict[str, Mapping[str, Any]] = {str(c["clause_id"]): c for c in clauses}
        node_ids = sorted(by_id.keys())
        # Directed edge: older_clause -> newer_clause (older is superseded by newer)
        adjacency: dict[str, list[str]] = {cid: [] for cid in node_ids}
        supersedes_map: dict[str, list[str]] = {cid: [] for cid in node_ids}

        for cid, clause in by_id.items():
            for old_id in clause.get("supersedes", ()):
                old_key = str(old_id)
                if old_key in by_id:
                    supersedes_map[cid].append(old_key)
                    if cid not in adjacency[old_key]:
                        adjacency[old_key].append(cid)

        sccs = tarjan_scc(node_ids, adjacency)
        cycle_diags: list[CycleDiagnostic] = []
        raw_cycles: list[tuple[str, ...]] = []
        working_adj: dict[str, set[str]] = {k: set(v) for k, v in adjacency.items()}

        for comp in sccs:
            is_self_loop = len(comp) == 1 and comp[0] in working_adj.get(comp[0], set())
            if len(comp) > 1 or is_self_loop:
                cycle_path = _extract_cycle_path(comp, working_adj)
                raw_cycles.append(cycle_path)
                if is_self_loop:
                    broken = (comp[0], comp[0])
                    working_adj[comp[0]].discard(comp[0])
                else:
                    # Break the back-edge targeting the oldest clause in SCC so newest clause remains head
                    comp_set = set(comp)
                    candidate_edges: list[tuple[str, str, str]] = []
                    for src in comp:
                        for dst in sorted(working_adj[src]):
                            if dst in comp_set:
                                dst_ts = str(by_id[dst].get("updated_at_utc", ""))
                                candidate_edges.append((dst_ts, dst, src))
                    candidate_edges.sort()
                    _, b_dst, b_src = candidate_edges[0]
                    broken = (b_src, b_dst)
                    working_adj[b_src].discard(b_dst)
                cycle_diags.append(
                    CycleDiagnostic(
                        scc_members=tuple(comp),
                        cycle_path=cycle_path,
                        broken_edge=broken,
                        resolution_mode="STRICT_REJECT" if strict_cycles else "BREAK_OLDEST_EDGE_TO_DAG",
                    )
                )

        if strict_cycles and raw_cycles:
            joined = "; ".join(" -> ".join(c) for c in raw_cycles)
            raise RevisionCycleError(f"Cyclic SOP revision chain detected: {joined}", tuple(raw_cycles))

        # Re-verify topological ordering via Kahn's algorithm on the resulting DAG
        in_degree: dict[str, int] = {cid: 0 for cid in node_ids}
        for src, dsts in working_adj.items():
            for dst in dsts:
                in_degree[dst] += 1

        ready = sorted(cid for cid, deg in in_degree.items() if deg == 0)
        topo_order: list[str] = []
        while ready:
            cur = ready.pop(0)
            topo_order.append(cur)
            for nxt in sorted(working_adj[cur]):
                in_degree[nxt] -= 1
                if in_degree[nxt] == 0:
                    ready.append(nxt)
            ready.sort()

        # Any clause with outgoing edge to an ACTIVE newer clause is superseded
        active_superseded_targets: dict[str, list[str]] = {}
        for src, dsts in working_adj.items():
            for dst in sorted(dsts):
                dst_status = str(by_id[dst].get("status", "ACTIVE")).upper()
                if dst_status == "ACTIVE":
                    active_superseded_targets.setdefault(src, []).append(dst)

        active_nodes: list[ResolvedClauseNode] = []
        blocked: list[BlockedClauseRecord] = []
        topo_pos = {cid: idx for idx, cid in enumerate(topo_order)}

        for cid in topo_order:
            clause = by_id[cid]
            status = str(clause.get("status", "ACTIVE")).upper()
            if status == "REVOKED":
                blocked.append(
                    BlockedClauseRecord(
                        clause_id=cid,
                        status=status,
                        reason_code="BLOCKED_REVOKED_CLAUSE",
                    )
                )
                continue
            if status in {"SUPERSEDED", "DRAFT", "ARCHIVED"}:
                blocked.append(
                    BlockedClauseRecord(
                        clause_id=cid,
                        status=status,
                        reason_code=f"BLOCKED_{status}_CLAUSE",
                        superseded_by=tuple(active_superseded_targets.get(cid, ())),
                    )
                )
                continue
            if cid in active_superseded_targets:
                blocked.append(
                    BlockedClauseRecord(
                        clause_id=cid,
                        status="SUPERSEDED",
                        reason_code="BLOCKED_TRANSITIVELY_SUPERSEDED",
                        superseded_by=tuple(active_superseded_targets[cid]),
                    )
                )
                continue

            lineage_items = tuple(sorted(supersedes_map.get(cid, ())))
            active_nodes.append(
                ResolvedClauseNode(
                    clause_id=cid,
                    title=str(clause.get("title", "")),
                    subsystem=str(clause.get("subsystem", "")),
                    min_role=str(clause.get("min_role", "SAFETY_DIRECTOR")),
                    lineage=lineage_items,
                    topo_order=topo_pos[cid],
                )
            )

        result = RevisionResolutionResult(
            edition_id=edition_id,
            config_hash=config_hash,
            is_dag_clean=(len(cycle_diags) == 0),
            active_clause_ids=tuple(node.clause_id for node in active_nodes),
            active_nodes=tuple(active_nodes),
            blocked_clauses=tuple(blocked),
            cycle_diagnostics=tuple(cycle_diags),
            topological_order=tuple(topo_order),
            cache_hit=False,
        )
        self._cache[cache_key] = result
        return result
