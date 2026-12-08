"""Service managing SOP edition lifecycle under BEGIN IMMEDIATE optimistic locks."""

from __future__ import annotations

import hashlib
import json
from datetime import datetime, timezone
from typing import Any, Mapping, Protocol, Sequence

from cableway_ops_rag.cable_cite_ledger.service import CableCiteLedger
from cableway_ops_rag.license_acl_pruner.service import LicenseAclPruner
from cableway_ops_rag.ropeway_rev_resolver.service import RopewayRevResolver
from cableway_ops_rag.wal_storage import WalDatabase

from .contracts import (
    EditionMutationReceipt,
    EditionSnapshot,
    InvalidationBroadcastReceipt,
    StaleRevisionError,
)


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
            )

        version = 1
        cfg_hash = compute_config_hash(edition_id, version, clauses, policy)
        clauses_json = json.dumps([dict(c) for c in clauses], ensure_ascii=False)
        policy_json = json.dumps(dict(policy), ensure_ascii=False)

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
        )

    def publish_edition(
        self,
        edition_id: str,
        expected_version: int,
        clauses: Sequence[Mapping[str, Any]],
        policy: Mapping[str, Any],
        issued_by: str,
        note: str = "",
    ) -> EditionMutationReceipt:
        """Publish a new SOP edition under BEGIN IMMEDIATE optimistic lock and broadcast invalidation."""
        now_utc = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        clauses_json = json.dumps([dict(c) for c in clauses], ensure_ascii=False)
        policy_json = json.dumps(dict(policy), ensure_ascii=False)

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

                new_ver = cur_ver + 1
                cfg_hash = compute_config_hash(edition_id, new_ver, clauses, policy)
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
        )

    def revoke_clause(
        self,
        clause_id: str,
        expected_version: int,
        new_edition_id: str,
        issued_by: str,
        note: str = "Revoked clause",
    ) -> EditionMutationReceipt:
        """Mark an existing clause REVOKED in a new monotonic edition and invalidate caches."""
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
        )

    def rollback_to_edition(
        self,
        target_edition_id: str,
        expected_version: int,
        issued_by: str,
        note: str = "Safety rollback",
    ) -> EditionMutationReceipt:
        """Roll back active content to a prior edition under monotonic version bump."""
        target = self.db.fetch_edition(target_edition_id)
        if target is None:
            raise KeyError(f"Target edition {target_edition_id} does not exist")
        now_utc = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        rollback_id = f"{target_edition_id}-RB-{expected_version + 1}"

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

                new_ver = cur_ver + 1
                clauses = target["clauses"]
                policy = target["policy"]
                cfg_hash = compute_config_hash(rollback_id, new_ver, clauses, policy)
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
        )
