import json
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from pathlib import Path

from cableway_ops_rag.cable_cite_ledger import CableCiteLedger
from cableway_ops_rag.cli import run_degraded
from cableway_ops_rag.http_server import create_http_server
from cableway_ops_rag.license_acl_pruner import LicenseAclPruner, TechnicianCredential
from cableway_ops_rag.rag_service import CablewayOpsRagEngine
from cableway_ops_rag.ropeway_edition_vault import (
    ADJUDICATION_RULE_CODE,
    EditionPublishRejectedError,
    RopewayEditionVault,
)
from cableway_ops_rag.ropeway_rev_resolver import RopewayRevResolver
from cableway_ops_rag.wal_storage import WalDatabase

CYCLIC_CLAUSES = [
    {
        "clause_id": "CW-CYC-A",
        "title": "制动油压复核条款A",
        "subsystem": "HYDRAULIC_BRAKE",
        "min_role": "SENIOR_TECH",
        "status": "ACTIVE",
        "supersedes": ["CW-CYC-C"],
        "updated_at_utc": "2026-02-01T00:00:00Z",
    },
    {
        "clause_id": "CW-CYC-B",
        "title": "制动油压复核条款B",
        "subsystem": "HYDRAULIC_BRAKE",
        "min_role": "SENIOR_TECH",
        "status": "ACTIVE",
        "supersedes": ["CW-CYC-A"],
        "updated_at_utc": "2026-03-01T00:00:00Z",
    },
    {
        "clause_id": "CW-CYC-C",
        "title": "制动油压复核条款C",
        "subsystem": "HYDRAULIC_BRAKE",
        "min_role": "SENIOR_TECH",
        "status": "ACTIVE",
        "supersedes": ["CW-CYC-B"],
        "updated_at_utc": "2026-04-01T00:00:00Z",
    },
]

BASE_CLAUSES = [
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
        "updated_at_utc": "2026-01-01T00:00:00Z",
        "body": "扭矩185N·m紧固",
    }
]

BASE_POLICY = {
    "role_hierarchy": {"JUNIOR_TECH": 1, "INTERMEDIATE_TECH": 2, "SENIOR_TECH": 3, "SAFETY_DIRECTOR": 4}
}

OVERLAPPING_POLICY = {
    **BASE_POLICY,
    "acl_policy_windows": [
        {
            "window_id": "WIN-A",
            "subsystem": "HYDRAULIC_BRAKE",
            "min_role": "SENIOR_TECH",
            "effective_from": "2026-01-01T00:00:00Z",
            "effective_until": "2026-12-01T00:00:00Z",
        },
        {
            "window_id": "WIN-B",
            "subsystem": "HYDRAULIC_BRAKE",
            "min_role": "SAFETY_DIRECTOR",
            "effective_from": "2026-06-01T00:00:00Z",
            "effective_until": "2027-01-01T00:00:00Z",
        },
    ],
}


class TestEditionPublishGuardrails(unittest.TestCase):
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
        self.vault.bootstrap_seed("SOP-R1", BASE_CLAUSES, BASE_POLICY)

    def tearDown(self) -> None:
        self.tmpdir.cleanup()

    def test_cyclic_draft_publish_fails_and_retains_old_edition(self) -> None:
        with self.assertRaises(EditionPublishRejectedError) as ctx:
            self.vault.publish_edition(
                edition_id="SOP-R2-CYCLIC",
                expected_version=1,
                clauses=CYCLIC_CLAUSES,
                policy=BASE_POLICY,
                issued_by="director_a",
            )
        err = ctx.exception
        self.assertEqual(err.reason_code, "EDITION_DRAFT_REVISION_CYCLE")
        self.assertTrue(err.cycles)
        self.assertEqual(err.retained_edition_id, "SOP-R1")
        self.assertEqual(err.retained_version, 1)
        # Old edition fully retained: pointer and version untouched
        active = self.vault.get_active_edition()
        self.assertEqual(active.edition_id, "SOP-R1")
        self.assertEqual(active.version, 1)
        self.assertEqual(len(self.db.list_editions()), 1)

    def test_overlapping_policy_window_draft_publish_fails(self) -> None:
        with self.assertRaises(EditionPublishRejectedError) as ctx:
            self.vault.publish_edition(
                edition_id="SOP-R2-OVERLAP",
                expected_version=1,
                clauses=BASE_CLAUSES,
                policy=OVERLAPPING_POLICY,
                issued_by="director_a",
            )
        err = ctx.exception
        self.assertEqual(err.reason_code, "ACL_POLICY_WINDOW_OVERLAP")
        self.assertEqual(len(err.window_overlaps), 1)
        self.assertEqual(err.window_overlaps[0]["subsystem"], "HYDRAULIC_BRAKE")
        active = self.vault.get_active_edition()
        self.assertEqual(active.edition_id, "SOP-R1")
        self.assertEqual(active.version, 1)

    def test_successful_publish_attaches_and_persists_queryable_receipt(self) -> None:
        updated = BASE_CLAUSES + [
            {
                "clause_id": "CW-GRIP-102",
                "title": "抱索器钳口间隙",
                "subsystem": "DETACHABLE_GRIP",
                "station_scope": ["SUMMIT_ST"],
                "min_role": "JUNIOR_TECH",
                "status": "ACTIVE",
                "supersedes": [],
                "updated_at_utc": "2026-03-01T00:00:00Z",
            }
        ]
        receipt = self.vault.publish_edition(
            edition_id="SOP-R2",
            expected_version=1,
            clauses=updated,
            policy=BASE_POLICY,
            issued_by="director_a",
        )
        qr = receipt.queryable_receipt
        self.assertIsNotNone(qr)
        self.assertEqual(qr.adjudication_rule, ADJUDICATION_RULE_CODE)
        queryable_ids = {entry.clause_id for entry in qr.queryable_clauses}
        self.assertEqual(queryable_ids, {"CW-GRIP-101", "CW-GRIP-102"})
        for entry in qr.queryable_clauses:
            self.assertEqual(entry.basis_code, "QUERYABLE_ACTIVE_HEAD")
            self.assertTrue(entry.basis_detail)
        # Receipt persisted atomically with the edition commit
        persisted = self.db.fetch_latest_edition_receipt()
        self.assertIsNotNone(persisted)
        self.assertEqual(persisted["edition_id"], "SOP-R2")
        self.assertEqual(persisted["receipt"]["receipt_id"], qr.receipt_id)

    def test_legacy_cyclic_edition_receipt_records_every_cycle_member(self) -> None:
        legacy_db = WalDatabase(Path(self.tmpdir.name) / "legacy.sqlite3")
        legacy_vault = RopewayEditionVault(legacy_db)
        legacy_vault.bootstrap_seed("SOP-LEGACY", CYCLIC_CLAUSES, BASE_POLICY)
        qr = legacy_vault.current_queryable_receipt()

        self.assertEqual(len(qr.cycle_records), 1)
        record = qr.cycle_records[0]
        # No cycle member record lost: all three clauses accounted for
        self.assertEqual(set(record.scc_members), {"CW-CYC-A", "CW-CYC-B", "CW-CYC-C"})
        # Newest revision survives as the only queryable head; others blocked
        self.assertEqual(record.surviving_clause_id, "CW-CYC-C")
        self.assertEqual(set(record.blocked_member_ids), {"CW-CYC-A", "CW-CYC-B"})
        self.assertEqual(record.broken_edge, ("CW-CYC-C", "CW-CYC-A"))

        queryable = {entry.clause_id: entry for entry in qr.queryable_clauses}
        self.assertIn("CW-CYC-C", queryable)
        self.assertEqual(queryable["CW-CYC-C"].basis_code, "QUERYABLE_CYCLE_SURVIVOR")
        blocked = {item.clause_id: item for item in qr.blocked_clauses}
        self.assertEqual(blocked["CW-CYC-A"].reason_code, "BLOCKED_TRANSITIVELY_SUPERSEDED")
        self.assertEqual(blocked["CW-CYC-B"].reason_code, "BLOCKED_TRANSITIVELY_SUPERSEDED")
        # Persisted receipt keeps the cycle record durable
        persisted = legacy_db.fetch_latest_edition_receipt()
        self.assertEqual(len(persisted["receipt"]["cycle_records"]), 1)

    def test_revoke_clause_invalidates_retrieval_caches_immediately(self) -> None:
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
        # Warm all three retrieval-side caches
        self.acl.prune_clauses(ed1.clauses, cred, "SUMMIT_ST", "2026-06-15T08:00:00Z", ed1.edition_id, ed1.config_hash)
        self.rev.resolve_revisions(ed1.clauses, ed1.edition_id, ed1.config_hash)
        self.ledger.list_entries()

        receipt = self.vault.revoke_clause(
            clause_id="CW-GRIP-101",
            expected_version=1,
            new_edition_id="SOP-R2-REV",
            issued_by="safety_director",
        )
        cleared = receipt.broadcast.targets_cleared
        self.assertEqual(cleared["license_acl_pruner"], 1)
        self.assertEqual(cleared["ropeway_rev_resolver"], 1)
        self.assertEqual(cleared["cable_cite_ledger"], 1)

        # Post-withdrawal resolution is a fresh miss, and the revoked clause is blocked
        active = self.vault.get_active_edition()
        resolved = self.rev.resolve_revisions(active.clauses, active.edition_id, active.config_hash)
        self.assertFalse(resolved.cache_hit)
        self.assertNotIn("CW-GRIP-101", resolved.active_clause_ids)

        qr = receipt.queryable_receipt
        self.assertIsNotNone(qr)
        self.assertEqual(qr.queryable_clauses, ())
        blocked = {item.clause_id: item for item in qr.blocked_clauses}
        self.assertEqual(blocked["CW-GRIP-101"].reason_code, "BLOCKED_REVOKED_CLAUSE")

    def test_revoke_on_legacy_cyclic_edition_not_blocked_by_guardrails(self) -> None:
        legacy_db = WalDatabase(Path(self.tmpdir.name) / "legacy_revoke.sqlite3")
        legacy_vault = RopewayEditionVault(legacy_db)
        legacy_vault.bootstrap_seed("SOP-LEGACY", CYCLIC_CLAUSES, BASE_POLICY)
        receipt = legacy_vault.revoke_clause(
            clause_id="CW-CYC-C",
            expected_version=1,
            new_edition_id="SOP-LEGACY-R2",
            issued_by="safety_director",
        )
        self.assertEqual(receipt.version, 2)
        blocked = {item.clause_id for item in receipt.queryable_receipt.blocked_clauses}
        self.assertIn("CW-CYC-C", blocked)


class TestEditionReceiptHttp(unittest.TestCase):
    def setUp(self) -> None:
        self.tmpdir = tempfile.TemporaryDirectory()
        self.engine = CablewayOpsRagEngine(
            db_path=Path(self.tmpdir.name) / "http.sqlite3",
            ledger_export_path=Path(self.tmpdir.name) / "ledger.json",
        )
        self.server = create_http_server(host="127.0.0.1", port=0, engine=self.engine)
        self.port = self.server.server_address[1]
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self.tmpdir.cleanup()

    def _post(self, path: str, payload: dict) -> tuple[int, dict]:
        req = urllib.request.Request(
            f"http://127.0.0.1:{self.port}{path}",
            data=json.dumps(payload).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=3) as resp:
                return resp.status, json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as err:
            return err.code, json.loads(err.read().decode("utf-8"))

    def test_http_publish_cyclic_draft_returns_422_and_retains_version(self) -> None:
        code, data = self._post("/api/editions/publish", {
            "edition_id": "SOP-CYCLIC-HTTP",
            "expected_version": 1,
            "clauses": CYCLIC_CLAUSES,
            "issued_by": "http_tester",
        })
        self.assertEqual(code, 422)
        self.assertEqual(data["error"], "EDITION_PUBLISH_REJECTED")
        self.assertEqual(data["reason_code"], "EDITION_DRAFT_REVISION_CYCLE")
        self.assertEqual(data["retained_version"], 1)
        with urllib.request.urlopen(f"http://127.0.0.1:{self.port}/healthz", timeout=3) as resp:
            health = json.loads(resp.read().decode("utf-8"))
        self.assertEqual(health["active_version"], 1)

    def test_http_revoke_clause_and_queryable_receipt_endpoint(self) -> None:
        code, data = self._post("/api/editions/revoke-clause", {
            "clause_id": "CW-GRIP-101",
            "expected_version": 1,
            "new_edition_id": "SOP-CW-2026-R3",
            "issued_by": "http_tester",
        })
        self.assertEqual(code, 200)
        self.assertEqual(data["operation"], "PUBLISH")
        self.assertEqual(
            set(data["targets_cleared"].keys()),
            {"license_acl_pruner", "ropeway_rev_resolver", "cable_cite_ledger"},
        )
        receipt = data["queryable_receipt"]
        blocked_ids = {item["clause_id"] for item in receipt["blocked_clauses"]}
        self.assertIn("CW-GRIP-101", blocked_ids)
        queryable_ids = {item["clause_id"] for item in receipt["queryable_clauses"]}
        self.assertNotIn("CW-GRIP-101", queryable_ids)

        with urllib.request.urlopen(
            f"http://127.0.0.1:{self.port}/api/editions/queryable-receipt", timeout=3
        ) as resp:
            current = json.loads(resp.read().decode("utf-8"))
        self.assertEqual(current["edition_id"], "SOP-CW-2026-R3")
        self.assertEqual(current["adjudication_rule"], ADJUDICATION_RULE_CODE)
        current_queryable = {item["clause_id"] for item in current["queryable_clauses"]}
        self.assertNotIn("CW-GRIP-101", current_queryable)
        self.assertIn("CW-GRIP-102", current_queryable)


class TestDegradedDemoGuardrails(unittest.TestCase):
    def test_degraded_demo_reports_publish_guardrails_and_legacy_receipt(self) -> None:
        out = run_degraded()
        self.assertTrue(out["cyclic_publish_rejected"])
        self.assertTrue(out["overlap_publish_rejected"])
        self.assertEqual(out["cyclic_publish_retained_version"], 1)
        # Legacy cyclic edition: 1 three-member cycle + 1 self-loop, no record lost
        self.assertEqual(out["legacy_cycle_records"], 2)
        self.assertEqual(out["legacy_cycle_members_recorded"], 4)
        self.assertIn("CW-CYC-C", out["legacy_receipt_queryable"])
        self.assertIn("CW-SELF-Z", out["legacy_receipt_queryable"])


if __name__ == "__main__":
    unittest.main()
