"""Service for pre-retrieval certified-role ACL pruning and strict UTC [start, end) checks."""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any, Mapping, Sequence

from .contracts import (
    ROLE_RANK,
    AclDecision,
    AclPruneResult,
    PolicyWindow,
    TechnicianCredential,
    WindowOverlapDiagnostic,
)


def parse_utc_timestamp(ts_text: str) -> float:
    """Parse ISO-8601 timestamp with Z or explicit offset into UTC epoch seconds."""
    cleaned = ts_text.strip()
    if not cleaned:
        raise ValueError("Empty timestamp string")
    if cleaned.endswith("Z") or cleaned.endswith("z"):
        cleaned = cleaned[:-1] + "+00:00"
    dt = datetime.fromisoformat(cleaned)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    else:
        dt = dt.astimezone(timezone.utc)
    return dt.timestamp()


def is_in_half_open_window(query_epoch: float, start_epoch: float, end_epoch: float) -> bool:
    """Return True strictly when start_epoch <= query_epoch < end_epoch."""
    if end_epoch <= start_epoch:
        return False
    return start_epoch <= query_epoch < end_epoch


class LicenseAclPruner:
    """Filters maintenance clauses prior to retrieval using technician certs and UTC windows."""

    def __init__(self, role_hierarchy: dict[str, int] | None = None) -> None:
        self.role_hierarchy = dict(role_hierarchy or ROLE_RANK)
        self._active_config_hash: str = ""
        self._cache: dict[tuple[str, str, str, str, int], AclPruneResult] = {}
        self.invalidation_log: list[dict[str, str]] = []

    def invalidate_edition(self, config_hash: str, edition_id: str = "", reason: str = "") -> int:
        """Clear cached ACL pruning results whenever edition config_hash changes."""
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

    def detect_window_overlaps(self, windows: Sequence[PolicyWindow | Mapping[str, Any]]) -> list[WindowOverlapDiagnostic]:
        """Detect overlapping half-open UTC intervals [start, end) within the same subsystem."""
        parsed: list[tuple[PolicyWindow, float, float]] = []
        for item in windows:
            win = (
                item
                if isinstance(item, PolicyWindow)
                else PolicyWindow(
                    window_id=str(item["window_id"]),
                    subsystem=str(item["subsystem"]),
                    min_role=str(item["min_role"]),
                    effective_from=str(item["effective_from"]),
                    effective_until=str(item["effective_until"]),
                )
            )
            start_ep = parse_utc_timestamp(win.effective_from)
            end_ep = parse_utc_timestamp(win.effective_until)
            if end_ep > start_ep:
                parsed.append((win, start_ep, end_ep))

        overlaps: list[WindowOverlapDiagnostic] = []
        by_sub: dict[str, list[tuple[PolicyWindow, float, float]]] = {}
        for entry in parsed:
            by_sub.setdefault(entry[0].subsystem, []).append(entry)

        for subsystem, items in sorted(by_sub.items()):
            items.sort(key=lambda x: (x[1], x[2], x[0].window_id))
            for idx in range(len(items)):
                win_a, s_a, e_a = items[idx]
                for jdx in range(idx + 1, len(items)):
                    win_b, s_b, e_b = items[jdx]
                    # Strictly abutting intervals (e_a == s_b) do NOT overlap under [start, end)
                    if s_b < e_a:
                        w_first, w_second = sorted((win_a.window_id, win_b.window_id))
                        overlaps.append(
                            WindowOverlapDiagnostic(
                                subsystem=subsystem,
                                window_a=w_first,
                                window_b=w_second,
                                overlap_start_epoch=max(s_a, s_b),
                                overlap_end_epoch=min(e_a, e_b),
                            )
                        )
        return overlaps

    def validate_credential(self, cred: TechnicianCredential, query_epoch: float) -> tuple[bool, str]:
        """Verify technician license suspension status, role rank, and half-open UTC validity."""
        if cred.suspended:
            return False, "CERT_SUSPENDED"
        if cred.role_level not in self.role_hierarchy:
            return False, "UNKNOWN_ROLE_LEVEL"
        start_ep = parse_utc_timestamp(cred.valid_from)
        end_ep = parse_utc_timestamp(cred.valid_until)
        if end_ep <= start_ep:
            return False, "INVALID_CERT_WINDOW"
        if query_epoch < start_ep:
            return False, "CERT_NOT_YET_VALID"
        if query_epoch >= end_ep:
            return False, "CERT_EXPIRED"
        return True, "CERT_VALID"

    def _effective_min_role(
        self,
        clause: Mapping[str, Any],
        windows: Sequence[PolicyWindow | Mapping[str, Any]],
        query_epoch: float,
    ) -> str:
        base_role = str(clause.get("min_role", "SAFETY_DIRECTOR"))
        base_rank = self.role_hierarchy.get(base_role, 999)
        subsystem = str(clause.get("subsystem", ""))
        chosen_role = base_role
        chosen_rank = base_rank
        for item in windows:
            win = (
                item
                if isinstance(item, PolicyWindow)
                else PolicyWindow(
                    window_id=str(item["window_id"]),
                    subsystem=str(item["subsystem"]),
                    min_role=str(item["min_role"]),
                    effective_from=str(item["effective_from"]),
                    effective_until=str(item["effective_until"]),
                )
            )
            if win.subsystem != subsystem:
                continue
            w_start = parse_utc_timestamp(win.effective_from)
            w_end = parse_utc_timestamp(win.effective_until)
            if is_in_half_open_window(query_epoch, w_start, w_end):
                w_rank = self.role_hierarchy.get(win.min_role, 999)
                if w_rank > chosen_rank:
                    chosen_rank = w_rank
                    chosen_role = win.min_role
        return chosen_role

    def prune_clauses(
        self,
        clauses: Sequence[Mapping[str, Any]],
        credential: TechnicianCredential,
        station_id: str,
        query_time_utc: str,
        edition_id: str,
        config_hash: str,
        policy_windows: Sequence[PolicyWindow | Mapping[str, Any]] = (),
    ) -> AclPruneResult:
        """Prune SOP clauses prior to retrieval and guarantee zero unauthorized leakage."""
        if self._active_config_hash and self._active_config_hash != config_hash:
            self.invalidate_edition(config_hash, edition_id=edition_id, reason="CONFIG_HASH_MISMATCH")
        self._active_config_hash = config_hash

        query_epoch = parse_utc_timestamp(query_time_utc)
        cache_key = (config_hash, edition_id, credential.tech_id, station_id, int(query_epoch))
        cached = self._cache.get(cache_key)
        if cached is not None:
            return AclPruneResult(
                edition_id=cached.edition_id,
                config_hash=cached.config_hash,
                query_time_epoch=cached.query_time_epoch,
                credential_valid=cached.credential_valid,
                credential_status_code=cached.credential_status_code,
                eligible_clause_ids=cached.eligible_clause_ids,
                denied_decisions=cached.denied_decisions,
                window_overlaps=cached.window_overlaps,
                cache_hit=True,
            )

        overlaps = tuple(self.detect_window_overlaps(policy_windows))
        cred_ok, cred_code = self.validate_credential(credential, query_epoch)
        tech_rank = self.role_hierarchy.get(credential.role_level, -1)

        eligible: list[str] = []
        denied: list[AclDecision] = []

        for clause in clauses:
            cid = str(clause.get("clause_id", ""))
            subsystem = str(clause.get("subsystem", ""))
            stations = tuple(str(s) for s in clause.get("station_scope", ()))
            req_role = self._effective_min_role(clause, policy_windows, query_epoch)
            req_rank = self.role_hierarchy.get(req_role, 999)
            station_ok = (not stations) or (station_id in stations and station_id in credential.endorsed_stations)
            sub_ok = subsystem in credential.endorsed_subsystems

            if not cred_ok:
                denied.append(
                    AclDecision(
                        clause_id=cid,
                        allowed=False,
                        reason_code=cred_code,
                        required_role=req_role,
                        technician_role=credential.role_level,
                        station_matched=station_ok,
                        subsystem_matched=sub_ok,
                    )
                )
                continue

            c_from = clause.get("effective_from")
            c_until = clause.get("effective_until")
            if c_from and c_until:
                if not is_in_half_open_window(
                    query_epoch,
                    parse_utc_timestamp(str(c_from)),
                    parse_utc_timestamp(str(c_until)),
                ):
                    denied.append(
                        AclDecision(
                            clause_id=cid,
                            allowed=False,
                            reason_code="CLAUSE_WINDOW_EXPIRED",
                            required_role=req_role,
                            technician_role=credential.role_level,
                            station_matched=station_ok,
                            subsystem_matched=sub_ok,
                        )
                    )
                    continue

            if not station_ok:
                denied.append(
                    AclDecision(
                        clause_id=cid,
                        allowed=False,
                        reason_code="STATION_SCOPE_DENIED",
                        required_role=req_role,
                        technician_role=credential.role_level,
                        station_matched=False,
                        subsystem_matched=sub_ok,
                    )
                )
                continue

            if not sub_ok:
                denied.append(
                    AclDecision(
                        clause_id=cid,
                        allowed=False,
                        reason_code="SUBSYSTEM_ENDORSEMENT_MISSING",
                        required_role=req_role,
                        technician_role=credential.role_level,
                        station_matched=True,
                        subsystem_matched=False,
                    )
                )
                continue

            if tech_rank < req_rank:
                denied.append(
                    AclDecision(
                        clause_id=cid,
                        allowed=False,
                        reason_code="ROLE_LEVEL_INSUFFICIENT",
                        required_role=req_role,
                        technician_role=credential.role_level,
                        station_matched=True,
                        subsystem_matched=True,
                    )
                )
                continue

            eligible.append(cid)

        result = AclPruneResult(
            edition_id=edition_id,
            config_hash=config_hash,
            query_time_epoch=query_epoch,
            credential_valid=cred_ok,
            credential_status_code=cred_code,
            eligible_clause_ids=tuple(eligible),
            denied_decisions=tuple(denied),
            window_overlaps=overlaps,
            cache_hit=False,
        )
        self._cache[cache_key] = result
        return result
