import json
import tempfile
import unittest
from pathlib import Path

from cableway_ops_rag.cable_cite_ledger import CableCiteLedger
from cableway_ops_rag.wal_storage import WalDatabase


class TestCableCiteLedger(unittest.TestCase):
    def setUp(self) -> None:
        self.tmpdir = tempfile.TemporaryDirectory()
        self.db = WalDatabase(Path(self.tmpdir.name) / "ledger.sqlite3")
        self.ledger = CableCiteLedger(self.db)

    def tearDown(self) -> None:
        self.tmpdir.cleanup()

    def test_append_and_verify_hash_chain_integrity(self) -> None:
        e1 = self.ledger.append_receipt(
            entry_id="CHK-01",
            edition_id="SOP-R1",
            config_hash="cfg-1",
            tech_id="TECH-SR-03",
            role_level="SENIOR_TECH",
            station_id="SUMMIT_ST",
            query_text="抱索器碟簧扭矩",
            decision_status="ISSUED",
            reason_code="CHECKLIST_VERIFIED",
            cited_clauses=("CW-GRIP-101",),
            checklist_lines=("以185N·m紧固 [CW-GRIP-101@SOP-R1]",),
            recorded_at_utc="2026-06-15T08:00:00Z",
        )
        e2 = self.ledger.append_receipt(
            entry_id="CHK-02",
            edition_id="SOP-R1",
            config_hash="cfg-1",
            tech_id="TECH-JR-01",
            role_level="JUNIOR_TECH",
            station_id="MID_ST",
            query_text="风速旁路",
            decision_status="NO_AUTHORIZED_MATCH",
            reason_code="ACL_PRUNED_ALL_CANDIDATES",
            cited_clauses=(),
            checklist_lines=(),
            recorded_at_utc="2026-06-15T08:05:00Z",
        )
        self.assertEqual(e2.prev_hash, e1.entry_hash)
        verify = self.ledger.verify_chain()
        self.assertTrue(verify.valid)
        self.assertEqual(verify.checked_count, 2)
        self.assertEqual(verify.head_hash, e2.entry_hash)

    def test_tampered_row_fails_chain_verification(self) -> None:
        self.ledger.append_receipt(
            entry_id="CHK-10",
            edition_id="SOP-R1",
            config_hash="cfg-1",
            tech_id="TECH-SR-03",
            role_level="SENIOR_TECH",
            station_id="SUMMIT_ST",
            query_text="钢丝绳断丝",
            decision_status="ISSUED",
            reason_code="CHECKLIST_VERIFIED",
            cited_clauses=("CW-ROPE-201",),
            checklist_lines=("核查断丝 [CW-ROPE-201@SOP-R1]",),
            recorded_at_utc="2026-06-15T08:00:00Z",
        )
        with self.db.connect() as conn:
            conn.execute("BEGIN IMMEDIATE;")
            conn.execute("UPDATE cite_ledger_entries SET reason_code = 'TAMPERED' WHERE entry_id = 'CHK-10'")
            conn.execute("COMMIT;")
        verify = self.ledger.verify_chain()
        self.assertFalse(verify.valid)
        self.assertEqual(verify.reason_code, "ENTRY_HASH_MISMATCH")
        self.assertEqual(verify.broken_seq_no, 1)

    def test_broken_prev_hash_link_detected(self) -> None:
        self.ledger.append_receipt(
            entry_id="CHK-A",
            edition_id="SOP-R1",
            config_hash="cfg-1",
            tech_id="T1",
            role_level="JUNIOR_TECH",
            station_id="BASE_ST",
            query_text="托索轮",
            decision_status="ISSUED",
            reason_code="CHECKLIST_VERIFIED",
            cited_clauses=("CW-SHEAVE-501",),
            checklist_lines=("衬垫检查 [CW-SHEAVE-501@SOP-R1]",),
        )
        self.ledger.append_receipt(
            entry_id="CHK-B",
            edition_id="SOP-R1",
            config_hash="cfg-1",
            tech_id="T1",
            role_level="JUNIOR_TECH",
            station_id="BASE_ST",
            query_text="托索轮",
            decision_status="ISSUED",
            reason_code="CHECKLIST_VERIFIED",
            cited_clauses=("CW-SHEAVE-501",),
            checklist_lines=("RPD开关 [CW-SHEAVE-501@SOP-R1]",),
        )
        with self.db.connect() as conn:
            conn.execute("BEGIN IMMEDIATE;")
            conn.execute("UPDATE cite_ledger_entries SET prev_hash = 'deadbeef' WHERE entry_id = 'CHK-B'")
            conn.execute("COMMIT;")
        verify = self.ledger.verify_chain()
        self.assertFalse(verify.valid)
        self.assertEqual(verify.reason_code, "BROKEN_PREV_HASH_LINK")
        self.assertEqual(verify.broken_seq_no, 2)

    def test_atomic_snapshot_export_with_os_replace(self) -> None:
        self.ledger.append_receipt(
            entry_id="CHK-EXP",
            edition_id="SOP-R1",
            config_hash="cfg-9",
            tech_id="T2",
            role_level="SENIOR_TECH",
            station_id="SUMMIT_ST",
            query_text="制动器标定",
            decision_status="ISSUED",
            reason_code="CHECKLIST_VERIFIED",
            cited_clauses=("CW-BRAKE-301",),
            checklist_lines=("蓄能器压力 [CW-BRAKE-301@SOP-R1]",),
        )
        target = Path(self.tmpdir.name) / "exports" / "snapshot.json"
        receipt = self.ledger.export_snapshot(target)
        self.assertTrue(target.is_file())
        self.assertTrue(receipt.chain_valid)
        self.assertEqual(receipt.entry_count, 1)
        data = json.loads(target.read_text(encoding="utf-8"))
        self.assertEqual(data["entries"][0]["entry_id"], "CHK-EXP")
        leftover_tmps = list(target.parent.glob(".ledger_tmp_*"))
        self.assertEqual(leftover_tmps, [])

    def test_empty_ledger_verification_is_valid(self) -> None:
        verify = self.ledger.verify_chain()
        self.assertTrue(verify.valid)
        self.assertEqual(verify.checked_count, 0)

    def test_cache_invalidation_clears_summary_cache(self) -> None:
        self.ledger.list_entries(limit=50)
        cleared = self.ledger.invalidate_edition("new-cfg-hash", edition_id="SOP-R3", reason="ROLLBACK")
        self.assertEqual(cleared, 1)
        self.assertEqual(self.ledger.invalidation_log[-1]["config_hash"], "new-cfg-hash")


if __name__ == "__main__":
    unittest.main()
