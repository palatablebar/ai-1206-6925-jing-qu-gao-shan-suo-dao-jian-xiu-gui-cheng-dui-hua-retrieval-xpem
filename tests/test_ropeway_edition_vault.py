import tempfile
import unittest
from pathlib import Path

from cableway_ops_rag.cable_cite_ledger import CableCiteLedger
from cableway_ops_rag.license_acl_pruner import LicenseAclPruner, TechnicianCredential
from cableway_ops_rag.ropeway_edition_vault import RopewayEditionVault, StaleRevisionError
from cableway_ops_rag.ropeway_rev_resolver import RopewayRevResolver
from cableway_ops_rag.wal_storage import WalDatabase


class TestRopewayEditionVault(unittest.TestCase):
    def setUp(self) -> None:
        self.tmpdir = tempfile.TemporaryDirectory()
        self.db = WalDatabase(Path(self.tmpdir.name) / "vault.sqlite3")
        self.acl = LicenseAclPruner()
        self.rev = RopewayRevResolver()
        self.ledger = CableCiteLedger(self.db)
        self.vault = RopewayEditionVault(
            self.db,
            acl_pruner=self.acl,
            rev_resolver=self.rev,
            cite_ledger=self.ledger,
        )
        self.base_clauses = [
            {
                "clause_id": "CW-GRIP-101",
                "title": "抱索器碟簧预紧",
                "subsystem": "DETACHABLE_GRIP",
                "station_scope": ["SUMMIT_ST"],
                "min_role": "INTERMEDIATE_TECH",
                "status": "ACTIVE",
                "supersedes": [],
                "effective_from": "2026-01-01T00:00:00Z",
                "effective_until": "2027-01-01T00:00:00Z",
                "body": "扭矩185N·m紧固",
            }
        ]
        self.policy = {"role_hierarchy": {"JUNIOR_TECH": 1, "INTERMEDIATE_TECH": 2, "SENIOR_TECH": 3, "SAFETY_DIRECTOR": 4}}
        self.vault.bootstrap_seed("SOP-R1", self.base_clauses, self.policy)

    def tearDown(self) -> None:
        self.tmpdir.cleanup()

    def test_wal_optimistic_lock_rejects_stale_revision(self) -> None:
        r2 = self.vault.publish_edition(
            edition_id="SOP-R2",
            expected_version=1,
            clauses=self.base_clauses,
            policy=self.policy,
            issued_by="director_a",
            note="正常换版",
        )
        self.assertEqual(r2.version, 2)
        with self.assertRaises(StaleRevisionError) as ctx:
            self.vault.publish_edition(
                edition_id="SOP-R2-STALE",
                expected_version=1,
                clauses=self.base_clauses,
                policy=self.policy,
                issued_by="director_b",
                note="过期并发提交",
            )
        self.assertEqual(ctx.exception.expected_version, 1)
        self.assertEqual(ctx.exception.actual_version, 2)
        self.assertEqual(self.vault.get_active_edition().edition_id, "SOP-R2")

    def test_publish_broadcasts_config_hash_to_three_modules(self) -> None:
        cred = TechnicianCredential(
            tech_id="T1",
            name="李工",
            cert_no="C1",
            role_level="INTERMEDIATE_TECH",
            endorsed_stations=("SUMMIT_ST",),
            endorsed_subsystems=("DETACHABLE_GRIP",),
            valid_from="2026-01-01T00:00:00Z",
            valid_until="2027-01-01T00:00:00Z",
        )
        ed1 = self.vault.get_active_edition()
        self.acl.prune_clauses(ed1.clauses, cred, "SUMMIT_ST", "2026-06-15T08:00:00Z", ed1.edition_id, ed1.config_hash)
        self.rev.resolve_revisions(ed1.clauses, ed1.edition_id, ed1.config_hash)
        self.ledger.list_entries()

        receipt = self.vault.publish_edition(
            edition_id="SOP-R2",
            expected_version=1,
            clauses=self.base_clauses,
            policy=self.policy,
            issued_by="director_a",
        )
        self.assertEqual(receipt.broadcast.targets_cleared["license_acl_pruner"], 1)
        self.assertEqual(receipt.broadcast.targets_cleared["ropeway_rev_resolver"], 1)
        self.assertEqual(receipt.broadcast.targets_cleared["cable_cite_ledger"], 1)

    def test_revoke_clause_creates_new_version_and_marks_revoked(self) -> None:
        receipt = self.vault.revoke_clause(
            clause_id="CW-GRIP-101",
            expected_version=1,
            new_edition_id="SOP-R2-REV",
            issued_by="safety_director",
        )
        self.assertEqual(receipt.version, 2)
        active = self.vault.get_active_edition()
        self.assertEqual(active.clauses[0]["status"], "REVOKED")

    def test_revoke_unknown_clause_raises_key_error(self) -> None:
        with self.assertRaises(KeyError):
            self.vault.revoke_clause("NON-EXISTENT", expected_version=1, new_edition_id="SOP-X", issued_by="ops")

    def test_rollback_to_prior_edition_increments_monotonic_version(self) -> None:
        modified = [dict(self.base_clauses[0], min_role="SENIOR_TECH")]
        self.vault.publish_edition("SOP-R2", expected_version=1, clauses=modified, policy=self.policy, issued_by="ops")
        rb = self.vault.rollback_to_edition("SOP-R1", expected_version=2, issued_by="director")
        self.assertEqual(rb.version, 3)
        self.assertEqual(rb.operation, "ROLLBACK")
        active = self.vault.get_active_edition()
        self.assertEqual(active.clauses[0]["min_role"], "INTERMEDIATE_TECH")

    def test_invalidation_events_persisted_in_sqlite_wal(self) -> None:
        self.vault.publish_edition("SOP-R2", expected_version=1, clauses=self.base_clauses, policy=self.policy, issued_by="ops")
        events = self.db.list_invalidation_events()
        self.assertGreaterEqual(len(events), 2)
        self.assertEqual(events[-1]["reason"], "EDITION_PUBLISHED")
        self.assertEqual(len(events[-1]["targets"]), 3)


if __name__ == "__main__":
    unittest.main()
