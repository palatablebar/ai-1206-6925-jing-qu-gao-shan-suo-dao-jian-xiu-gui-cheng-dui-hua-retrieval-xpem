"""Service managing SOP edition lifecycle under BEGIN IMMEDIATE optimistic locks."""

from __future__ import annotations

import hashlib
import json
from datetime import datetime, timezone
from typing import Any, Mapping, Protocol, Sequence

from cableway_ops_rag.cable_cite_ledger.service import CableCiteLedger
from cableway_ops_rag.license_acl_pruner.service import LicenseAclPruner
from cableway_ops_rag.ropeway_rev_resolver.service import RopewayRevResolver
from cableway_ops_rag.ropeway_rev_resolver.contracts import RevisionCycleError
from cableway_ops_rag.wal_storage import WalDatabase

from .contracts import (
    CycleRecord,
    EditionMutationReceipt,
    EditionPublishRejectedError,
    EditionSnapshot,
    InvalidationBroadcastReceipt,
    QueryableClauseEntry,
    QueryableClauseReceipt,
    ReceiptBlockedClause,
    StaleRevisionError,
)

ADJUDICATION_RULE_CODE = "TARJAN_SCC_BREAK_EDGE_TO_OLDEST_KEEP_NEWEST_HEAD"
ADJUDICATION_RULE_DETAIL = (
    "迭代 Tarjan 强连通分量检环；对成环修订组按 (updated_at_utc, 源条文, 目标条文) 字典序"
    "断开指向最旧修订的回边，仅保留最新修订为可查链头，环内其余旧条按被替代阻断；"
    "不整组停用，保证值班员始终可查且不会查出互相矛盾的条款。"
)

_BASIS_DETAIL_BY_REASON = {
    "BLOCKED_REVOKED_CLAUSE": "条文已废止(REVOKED)，禁止召回与引用",
    "BLOCKED_SUPERSEDED_CLAUSE": "条文状态为已被替代(SUPERSEDED)，禁止召回",
    "BLOCKED_DRAFT_CLAUSE": "草稿状态未生效，禁止召回",
    "BLOCKED_ARCHIVED_CLAUSE": "条文已归档不再生效，禁止召回",
    "BLOCKED_TRANSITIVELY_SUPERSEDED": "存在指向活跃新条文的替代边，本条已被更新条文取代",
}


class CacheInvalidationTarget(Protocol):
    """Protocol implemented by downstream modules reacting to config_hash updates."""

    def invalidate_edition(self, config_hash: str, edition_id: str = "", reason: str = "") -> int: ...


def compute_config_hash(
    edition_id: str,
    version: int,
    clauses: Sequence[Mapping[str, Any]],
    policy: Mapping[str, Any],
) -> str:
    """Compute deterministic SHA-256 config fingerprint over edition, clauses, and policy."""
    normalized_clauses = sorted(
        (dict(c) for c in clauses),
        key=lambda item: str(item.get("clause_id", "")),
    )
    payload = json.dumps(
        {
            "edition_id": edition_id,
            "version": int(version),
            "clauses": normalized_clauses,
            "policy": dict(policy),
        },
        sort_keys=True,
        ensure_ascii=False,
        separators=(",", ":"),
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


class RopewayEditionVault:
    """Controls SOP edition release/revocation/rollback and broadcasts invalidation."""

    def __init__(
        self,
        db: WalDatabase,
        acl_pruner: LicenseAclPruner | None = None,
        rev_resolver: RopewayRevResolver | None = None,
        cite_ledger: CableCiteLedger | None = None,
    ) -> None:
        self.db = db
        self._acl_pruner = acl_pruner
        self._rev_resolver = rev_resolver
        self._targets: dict[str, CacheInvalidationTarget] = {}
        if acl_pruner is not None:
            self._targets["license_acl_pruner"] = acl_pruner
        if rev_resolver is not None:
            self._targets["ropeway_rev_resolver"] = rev_resolver
        if cite_ledger is not None:
            self._targets["cable_cite_ledger"] = cite_ledger

    def register_targets(
        self,
        acl_pruner: LicenseAclPruner,
        rev_resolver: RopewayRevResolver,
        cite_ledger: CableCiteLedger,
    ) -> None:
        """Bind the three downstream services requiring config_hash cache invalidation."""
        self._acl_pruner = acl_pruner
        self._rev_resolver = rev_resolver
        self._targets["license_acl_pruner"] = acl_pruner
        self._targets["ropeway_rev_resolver"] = rev_resolver
        self._targets["cable_cite_ledger"] = cite_ledger

    def _broadcast_invalidation(
        self,
        edition_id: str,
        version: int,
        config_hash: str,
        reason: str,
    ) -> InvalidationBroadcastReceipt:
        cleared: dict[str, int] = {}
        for name, target in self._targets.items():
            cleared[name] = int(target.invalidate_edition(config_hash, edition_id=edition_id, reason=reason))
        return InvalidationBroadcastReceipt(
            edition_id=edition_id,
            version=version,
            config_hash=config_hash,
            reason=reason,
            targets_cleared=cleared,
        )

    # ------------------------------------------------------------------
    # Draft guardrails: cyclic revisions or overlapping same-subsystem
    # ACL policy windows make a new draft unpublishable.
    # ------------------------------------------------------------------
    def validate_draft(
        self,
        clauses: Sequence[Mapping[str, Any]],
        policy: Mapping[str, Any],
        retained_edition_id: str = "",
        retained_version: int = 0,
    ) -> None:
        """Reject drafts with revision cycles or overlapping ACL policy windows."""
        probe = RopewayRevResolver()  # throwaway: never pollutes shared resolver cache
        cycles: tuple[tuple[str, ...], ...] = ()
        try:
            probe.resolve_revisions(
                clauses,
                edition_id="__draft_probe__",
                config_hash="__draft_probe__",
                strict_cycles=True,
            )
        except RevisionCycleError as err:
            cycles = tuple(tuple(path) for path in err.cycles)

        pruner = self._acl_pruner or LicenseAclPruner()
        overlap_diags = pruner.detect_window_overlaps(policy.get("acl_policy_windows", ()))
        overlaps = tuple(
            {
                "subsystem": diag.subsystem,
                "window_a": diag.window_a,
                "window_b": diag.window_b,
                "overlap_start_epoch": diag.overlap_start_epoch,
                "overlap_end_epoch": diag.overlap_end_epoch,
                "reason_code": diag.reason_code,
            }
            for diag in overlap_diags
        )

        if cycles or overlaps:
            if cycles and overlaps:
                reason_code = "EDITION_DRAFT_CYCLE_AND_WINDOW_OVERLAP"
            elif cycles:
                reason_code = "EDITION_DRAFT_REVISION_CYCLE"
            else:
                reason_code = "ACL_POLICY_WINDOW_OVERLAP"
            raise EditionPublishRejectedError(
                reason_code=reason_code,
                cycles=cycles,
                window_overlaps=overlaps,
                retained_edition_id=retained_edition_id,
                retained_version=retained_version,
            )

    # ------------------------------------------------------------------
    # Queryable-clause receipt: adjudicates which clauses remain
    # retrievable after an edition change and records every cycle member.
    # ------------------------------------------------------------------
    def build_queryable_receipt(
        self,
        edition_id: str,
        version: int,
        config_hash: str,
        clauses: Sequence[Mapping[str, Any]],
        policy: Mapping[str, Any],
        generated_at_utc: str | None = None,
        resolver: RopewayRevResolver | None = None,
    ) -> QueryableClauseReceipt:
        """Resolve the edition revision graph and issue the queryable-clause receipt."""
        ts = generated_at_utc or datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        active_resolver = resolver or self._rev_resolver or RopewayRevResolver()
        resolved = active_resolver.resolve_revisions(
            clauses=clauses,
            edition_id=edition_id,
            config_hash=config_hash,
            strict_cycles=False,
        )
        pruner = self._acl_pruner or LicenseAclPruner()
        overlaps = tuple(
            {
                "subsystem": diag.subsystem,
                "window_a": diag.window_a,
                "window_b": diag.window_b,
                "reason_code": diag.reason_code,
            }
            for diag in pruner.detect_window_overlaps(policy.get("acl_policy_windows", ()))
        )

        cycle_members: set[str] = set()
        for diag in resolved.cycle_diagnostics:
            cycle_members.update(diag.scc_members)

        active_ids = set(resolved.active_clause_ids)
        blocked_ids = {item.clause_id for item in resolved.blocked_clauses}

        queryable_entries: list[QueryableClauseEntry] = []
        for node in resolved.active_nodes:
            if node.clause_id in cycle_members:
                basis_code = "QUERYABLE_CYCLE_SURVIVOR"
                basis_detail = "成环修订组经仲裁：断开指向最旧修订的回边后，本条为最新修订链头，保留可查"
            else:
                basis_code = "QUERYABLE_ACTIVE_HEAD"
                basis_detail = "状态有效且在修订DAG中无活跃后继（未被替代、未废止）"
            queryable_entries.append(
                QueryableClauseEntry(
                    clause_id=node.clause_id,
                    title=node.title,
                    subsystem=node.subsystem,
                    min_role=node.min_role,
                    topo_order=node.topo_order,
                    basis_code=basis_code,
                    basis_detail=basis_detail,
                )
            )

        blocked_entries: list[ReceiptBlockedClause] = []
        for item in resolved.blocked_clauses:
            detail = _BASIS_DETAIL_BY_REASON.get(item.reason_code, "修订链仲裁阻断")
            if item.clause_id in cycle_members:
                detail += "；成环组仲裁：断开指向最旧修订的回边后，本条被最新修订替代"
            blocked_entries.append(
                ReceiptBlockedClause(
                    clause_id=item.clause_id,
                    status=item.status,
                    reason_code=item.reason_code,
                    basis_detail=detail,
                    superseded_by=item.superseded_by,
                )
            )

        cycle_records: list[CycleRecord] = []
        for diag in resolved.cycle_diagnostics:
            survivors = [m for m in diag.scc_members if m in active_ids]
            cycle_records.append(
                CycleRecord(
                    scc_members=diag.scc_members,
                    cycle_path=diag.cycle_path,
                    broken_edge=diag.broken_edge,
                    resolution_mode=diag.resolution_mode,
                    surviving_clause_id=survivors[0] if survivors else "",
                    blocked_member_ids=tuple(m for m in diag.scc_members if m in blocked_ids),
                )
            )

        return QueryableClauseReceipt(
            receipt_id=f"QRC-{edition_id}-v{version}",
            edition_id=edition_id,
            version=version,
            config_hash=config_hash,
            generated_at_utc=ts,
            adjudication_rule=ADJUDICATION_RULE_CODE,
            adjudication_detail=ADJUDICATION_RULE_DETAIL,
            queryable_clauses=tuple(queryable_entries),
            blocked_clauses=tuple(blocked_entries),
            cycle_records=tuple(cycle_records),
            window_overlaps=overlaps,
        )

    @staticmethod
    def _persist_receipt(conn: Any, receipt: QueryableClauseReceipt) -> None:
        """Persist the receipt inside the caller's transaction so records are never lost."""
        conn.execute(
            """
            INSERT OR REPLACE INTO sop_edition_receipts (
                receipt_id, edition_id, version, config_hash, receipt_json, created_at_utc
            ) VALUES (?, ?, ?, ?, ?, ?)
            """,
            (
                receipt.receipt_id,
                receipt.edition_id,
                receipt.version,
                receipt.config_hash,
                json.dumps(receipt.to_dict(), ensure_ascii=False),
                receipt.generated_at_utc,
            ),
        )

    def get_active_edition(self) -> EditionSnapshot:
        """Return currently active SOP edition snapshot from SQLite WAL store."""
        pointer = self.db.fetch_active_pointer()
        if pointer is None:
            raise RuntimeError("No active SOP edition initialized in vault")
        ed = self.db.fetch_edition(str(pointer["active_edition_id"]))
        if ed is None:
            raise RuntimeError(f"Active pointer references missing edition {pointer['active_edition_id']}")
        return EditionSnapshot(
            edition_id=str(ed["edition_id"]),
            version=int(ed["version"]),
            config_hash=str(ed["config_hash"]),
            status=str(ed["status"]),
            issued_at_utc=str(ed["issued_at_utc"]),
            issued_by=str(ed["issued_by"]),
            note=str(ed["note"]),
            clauses=tuple(ed["clauses"]),
            policy=dict(ed["policy"]),
        )

    def current_queryable_receipt(self) -> QueryableClauseReceipt:
        """Build the queryable-clause receipt for the currently active edition."""
        active = self.get_active_edition()
        return self.build_queryable_receipt(
            edition_id=active.edition_id,
            version=active.version,
            config_hash=active.config_hash,
            clauses=active.clauses,
            policy=active.policy,
        )

    def bootstrap_seed(
        self,
        edition_id: str,
        clauses: Sequence[Mapping[str, Any]],
        policy: Mapping[str, Any],
        issued_by: str = "system_bootstrap",
        note: str = "Initial seed edition",
    ) -> EditionMutationReceipt:
        """Initialize edition version 1 if vault is empty, else return active snapshot receipt."""
        now_utc = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        existing = self.db.fetch_active_pointer()
        if existing is not None:
            active = self.get_active_edition()
            receipt = self.build_queryable_receipt(
                edition_id=active.edition_id,
                version=active.version,
                config_hash=active.config_hash,
                clauses=active.clauses,
                policy=active.policy,
                generated_at_utc=now_utc,
            )
            with self.db.connect() as conn:
                conn.execute("BEGIN IMMEDIATE;")
                try:
                    self._persist_receipt(conn, receipt)
                    conn.execute("COMMIT;")
                except Exception:
                    conn.execute("ROLLBACK;")
                    raise
            broadcast = self._broadcast_invalidation(
                edition_id=str(existing["active_edition_id"]),
                version=int(existing["active_version"]),
                config_hash=str(existing["config_hash"]),
                reason="BOOTSTRAP_SYNC",
            )
            return EditionMutationReceipt(
                operation="BOOTSTRAP_EXISTING",
                edition_id=str(existing["active_edition_id"]),
                version=int(existing["active_version"]),
                previous_version=int(existing["active_version"]),
                config_hash=str(existing["config_hash"]),
                broadcast=broadcast,
                queryable_receipt=receipt,
            )

        version = 1
        cfg_hash = compute_config_hash(edition_id, version, clauses, policy)
        clauses_json = json.dumps([dict(c) for c in clauses], ensure_ascii=False)
        policy_json = json.dumps(dict(policy), ensure_ascii=False)
        # Legacy effective editions may carry revision cycles; the receipt adjudicates them.
        receipt = self.build_queryable_receipt(
            edition_id=edition_id,
            version=version,
            config_hash=cfg_hash,
            clauses=clauses,
            policy=policy,
            generated_at_utc=now_utc,
            resolver=RopewayRevResolver(),
        )

        with self.db.connect() as conn:
            conn.execute("BEGIN IMMEDIATE;")
            try:
                conn.execute(
                    """
                    INSERT OR REPLACE INTO sop_editions (
                        edition_id, version, config_hash, status, issued_at_utc,
                        issued_by, note, clauses_json, policy_json, created_at_utc
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (edition_id, version, cfg_hash, "ACTIVE", now_utc, issued_by, note, clauses_json, policy_json, now_utc),
                )
                conn.execute(
                    """
                    INSERT OR REPLACE INTO sop_active_pointer (
                        pointer_id, active_edition_id, active_version, config_hash, updated_at_utc
                    ) VALUES (1, ?, ?, ?, ?)
                    """,
                    (edition_id, version, cfg_hash, now_utc),
                )
                conn.execute(
                    """
                    INSERT INTO sop_invalidation_events (
                        edition_id, version, config_hash, reason, targets_json, emitted_at_utc
                    ) VALUES (?, ?, ?, ?, ?, ?)
                    """,
                    (edition_id, version, cfg_hash, "BOOTSTRAP_SEED", json.dumps(sorted(self._targets.keys())), now_utc),
                )
                self._persist_receipt(conn, receipt)
                conn.execute("COMMIT;")
            except Exception:
                conn.execute("ROLLBACK;")
                raise

        broadcast = self._broadcast_invalidation(edition_id, version, cfg_hash, "BOOTSTRAP_SEED")
        return EditionMutationReceipt(
            operation="BOOTSTRAP_SEED",
            edition_id=edition_id,
            version=version,
            previous_version=0,
            config_hash=cfg_hash,
            broadcast=broadcast,
            queryable_receipt=receipt,
        )

    def publish_edition(
        self,
        edition_id: str,
        expected_version: int,
        clauses: Sequence[Mapping[str, Any]],
        policy: Mapping[str, Any],
        issued_by: str,
        note: str = "",
        validate_draft: bool = True,
    ) -> EditionMutationReceipt:
        """Publish a new SOP edition under BEGIN IMMEDIATE optimistic lock and broadcast invalidation.

        New drafts forming a revision cycle or carrying overlapping same-subsystem ACL
        policy windows are rejected atomically: the previous active edition is retained.
        """
        now_utc = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        clauses_json = json.dumps([dict(c) for c in clauses], ensure_ascii=False)
        policy_json = json.dumps(dict(policy), ensure_ascii=False)

        pointer = self.db.fetch_active_pointer()
        retained_ed = str(pointer["active_edition_id"]) if pointer is not None else ""
        retained_ver = int(pointer["active_version"]) if pointer is not None else 0
        if validate_draft:
            self.validate_draft(
                clauses,
                policy,
                retained_edition_id=retained_ed,
                retained_version=retained_ver,
            )

        new_ver = retained_ver + 1
        cfg_hash = compute_config_hash(edition_id, new_ver, clauses, policy)
        receipt = self.build_queryable_receipt(
            edition_id=edition_id,
            version=new_ver,
            config_hash=cfg_hash,
            clauses=clauses,
            policy=policy,
            generated_at_utc=now_utc,
            resolver=RopewayRevResolver(),
        )

        with self.db.connect() as conn:
            conn.execute("BEGIN IMMEDIATE;")
            try:
                ptr = conn.execute(
                    "SELECT active_edition_id, active_version FROM sop_active_pointer WHERE pointer_id = 1"
                ).fetchone()
                cur_ver = int(ptr["active_version"]) if ptr is not None else 0
                cur_ed = str(ptr["active_edition_id"]) if ptr is not None else ""
                if expected_version != cur_ver:
                    conn.execute("ROLLBACK;")
                    raise StaleRevisionError(expected_version, cur_ver, cur_ed)

                if cur_ed:
                    conn.execute(
                        "UPDATE sop_editions SET status = 'SUPERSEDED' WHERE edition_id = ?",
                        (cur_ed,),
                    )
                conn.execute(
                    """
                    INSERT INTO sop_editions (
                        edition_id, version, config_hash, status, issued_at_utc,
                        issued_by, note, clauses_json, policy_json, created_at_utc
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (edition_id, new_ver, cfg_hash, "ACTIVE", now_utc, issued_by, note, clauses_json, policy_json, now_utc),
                )
                conn.execute(
                    """
                    INSERT OR REPLACE INTO sop_active_pointer (
                        pointer_id, active_edition_id, active_version, config_hash, updated_at_utc
                    ) VALUES (1, ?, ?, ?, ?)
                    """,
                    (edition_id, new_ver, cfg_hash, now_utc),
                )
                conn.execute(
                    """
                    INSERT INTO sop_invalidation_events (
                        edition_id, version, config_hash, reason, targets_json, emitted_at_utc
                    ) VALUES (?, ?, ?, ?, ?, ?)
                    """,
                    (edition_id, new_ver, cfg_hash, "EDITION_PUBLISHED", json.dumps(sorted(self._targets.keys())), now_utc),
                )
                self._persist_receipt(conn, receipt)
                conn.execute("COMMIT;")
            except StaleRevisionError:
                raise
            except Exception:
                conn.execute("ROLLBACK;")
                raise

        broadcast = self._broadcast_invalidation(edition_id, new_ver, cfg_hash, "EDITION_PUBLISHED")
        return EditionMutationReceipt(
            operation="PUBLISH",
            edition_id=edition_id,
            version=new_ver,
            previous_version=expected_version,
            config_hash=cfg_hash,
            broadcast=broadcast,
            queryable_receipt=receipt,
        )

    def revoke_clause(
        self,
        clause_id: str,
        expected_version: int,
        new_edition_id: str,
        issued_by: str,
        note: str = "Revoked clause",
    ) -> EditionMutationReceipt:
        """Mark an existing clause REVOKED in a new monotonic edition and invalidate caches.

        The withdrawal only flips one clause status, so it cannot introduce revision
        cycles; draft validation is skipped so safety withdrawals are never blocked
        by legacy cycle/overlap content in the carried-over edition.
        """
        current = self.get_active_edition()
        updated_clauses: list[dict[str, Any]] = []
        found = False
        for item in current.clauses:
            copy_item = dict(item)
            if str(copy_item.get("clause_id")) == clause_id:
                copy_item["status"] = "REVOKED"
                found = True
            updated_clauses.append(copy_item)
        if not found:
            raise KeyError(f"Clause {clause_id} not found in active edition {current.edition_id}")
        return self.publish_edition(
            edition_id=new_edition_id,
            expected_version=expected_version,
            clauses=updated_clauses,
            policy=current.policy,
            issued_by=issued_by,
            note=f"{note}: {clause_id}",
            validate_draft=False,
        )

    def rollback_to_edition(
        self,
        target_edition_id: str,
        expected_version: int,
        issued_by: str,
        note: str = "Safety rollback",
    ) -> EditionMutationReceipt:
        """Roll back active content to a prior edition under monotonic version bump.

        Rollback is the emergency escape hatch and is intentionally not gated by
        draft validation; the receipt still adjudicates and records any cycles.
        """
        target = self.db.fetch_edition(target_edition_id)
        if target is None:
            raise KeyError(f"Target edition {target_edition_id} does not exist")
        now_utc = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        rollback_id = f"{target_edition_id}-RB-{expected_version + 1}"

        clauses = target["clauses"]
        policy = target["policy"]
        pointer = self.db.fetch_active_pointer()
        new_ver = (int(pointer["active_version"]) if pointer is not None else 0) + 1
        cfg_hash = compute_config_hash(rollback_id, new_ver, clauses, policy)
        receipt = self.build_queryable_receipt(
            edition_id=rollback_id,
            version=new_ver,
            config_hash=cfg_hash,
            clauses=clauses,
            policy=policy,
            generated_at_utc=now_utc,
            resolver=RopewayRevResolver(),
        )

        with self.db.connect() as conn:
            conn.execute("BEGIN IMMEDIATE;")
            try:
                ptr = conn.execute(
                    "SELECT active_edition_id, active_version FROM sop_active_pointer WHERE pointer_id = 1"
                ).fetchone()
                cur_ver = int(ptr["active_version"]) if ptr is not None else 0
                cur_ed = str(ptr["active_edition_id"]) if ptr is not None else ""
                if expected_version != cur_ver:
                    conn.execute("ROLLBACK;")
                    raise StaleRevisionError(expected_version, cur_ver, cur_ed)
                if cur_ver + 1 != new_ver:
                    conn.execute("ROLLBACK;")
                    raise StaleRevisionError(expected_version, cur_ver, cur_ed)

                if cur_ed:
                    conn.execute(
                        "UPDATE sop_editions SET status = 'ROLLED_BACK' WHERE edition_id = ?",
                        (cur_ed,),
                    )
                conn.execute(
                    """
                    INSERT INTO sop_editions (
                        edition_id, version, config_hash, status, issued_at_utc,
                        issued_by, note, clauses_json, policy_json, created_at_utc
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        rollback_id,
                        new_ver,
                        cfg_hash,
                        "ACTIVE",
                        now_utc,
                        issued_by,
                        f"{note} -> {target_edition_id}",
                        json.dumps(clauses, ensure_ascii=False),
                        json.dumps(policy, ensure_ascii=False),
                        now_utc,
                    ),
                )
                conn.execute(
                    """
                    INSERT OR REPLACE INTO sop_active_pointer (
                        pointer_id, active_edition_id, active_version, config_hash, updated_at_utc
                    ) VALUES (1, ?, ?, ?, ?)
                    """,
                    (rollback_id, new_ver, cfg_hash, now_utc),
                )
                conn.execute(
                    """
                    INSERT INTO sop_invalidation_events (
                        edition_id, version, config_hash, reason, targets_json, emitted_at_utc
                    ) VALUES (?, ?, ?, ?, ?, ?)
                    """,
                    (rollback_id, new_ver, cfg_hash, "EDITION_ROLLBACK", json.dumps(sorted(self._targets.keys())), now_utc),
                )
                self._persist_receipt(conn, receipt)
                conn.execute("COMMIT;")
            except StaleRevisionError:
                raise
            except Exception:
                conn.execute("ROLLBACK;")
                raise

        broadcast = self._broadcast_invalidation(rollback_id, new_ver, cfg_hash, "EDITION_ROLLBACK")
        return EditionMutationReceipt(
            operation="ROLLBACK",
            edition_id=rollback_id,
            version=new_ver,
            previous_version=expected_version,
            config_hash=cfg_hash,
            broadcast=broadcast,
            queryable_receipt=receipt,
        )
