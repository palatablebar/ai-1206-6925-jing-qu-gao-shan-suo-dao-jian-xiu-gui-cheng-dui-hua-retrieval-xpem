import json
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from pathlib import Path

from cableway_ops_rag.cli import run_degraded, run_demo
from cableway_ops_rag.http_server import create_http_server
from cableway_ops_rag.license_acl_pruner import TechnicianCredential
from cableway_ops_rag.rag_service import CablewayOpsRagEngine


class TestEndToEndCablewayRag(unittest.TestCase):
    def setUp(self) -> None:
        self.tmpdir = tempfile.TemporaryDirectory()
        self.db_path = Path(self.tmpdir.name) / "e2e.sqlite3"
        self.export_path = Path(self.tmpdir.name) / "e2e_ledger.json"
        self.engine = CablewayOpsRagEngine(
            db_path=self.db_path,
            ledger_export_path=self.export_path,
        )
        self.senior = TechnicianCredential(
            tech_id="TECH-SR-03",
            name="王川",
            cert_no="TS-ROPE-SR-0109",
            role_level="SENIOR_TECH",
            endorsed_stations=("SUMMIT_ST", "MID_ST", "BASE_ST"),
            endorsed_subsystems=("DETACHABLE_GRIP", "WIRE_ROPE", "HYDRAULIC_BRAKE", "TOWER_SHEAVE"),
            valid_from="2025-01-01T00:00:00Z",
            valid_until="2028-01-01T00:00:00Z",
        )
        self.junior = TechnicianCredential(
            tech_id="TECH-JR-01",
            name="张林",
            cert_no="TS-ROPE-JR-0881",
            role_level="JUNIOR_TECH",
            endorsed_stations=("MID_ST", "BASE_ST"),
            endorsed_subsystems=("DETACHABLE_GRIP", "TOWER_SHEAVE"),
            valid_from="2025-01-01T00:00:00Z",
            valid_until="2028-01-01T00:00:00Z",
        )

    def tearDown(self) -> None:
        self.tmpdir.cleanup()

    def test_multiturn_dirty_query_returns_grounded_checklist_without_superseded(self) -> None:
        turns = [{"role": "user", "text": "山顶站抱索器碟形弹簧裂纹怎么复检？"}]
        res = self.engine.ask(
            query="那\u200b它\ufeff的Ｔ８２６紧固扭矩和钳口间隙呢？🔧",
            credential=self.senior,
            station_id="SUMMIT_ST",
            query_time_utc="2026-06-15T08:00:00Z",
            turns=turns,
        )
        self.assertEqual(res["decision_status"], "ISSUED")
        self.assertEqual(res["grounding_ratio"], 1.0)
        self.assertIn("CW-GRIP-101", res["cited_clauses"])
        self.assertNotIn("CW-GRIP-100", res["cited_clauses"])
        self.assertNotIn("CW-BRAKE-399", res["cited_clauses"])

    def test_junior_technician_zero_privilege_leakage_on_emergency_brake(self) -> None:
        res = self.engine.ask(
            query="紧急制动风速联锁旁路与安全总监特批停运条件",
            credential=self.junior,
            station_id="MID_ST",
            query_time_utc="2026-06-15T08:00:00Z",
        )
        self.assertNotEqual(res["decision_status"], "ISSUED")
        self.assertEqual(res["cited_clauses"], [])
        self.assertEqual(res["retrieved_clauses"], [])

    def test_edition_revocation_broadcast_invalidates_all_caches(self) -> None:
        first = self.engine.ask(
            query="T826抱索器碟形弹簧预紧扭矩",
            credential=self.senior,
            station_id="SUMMIT_ST",
            query_time_utc="2026-06-15T08:00:00Z",
        )
        self.assertIn("CW-GRIP-101", first["cited_clauses"])

        rev_receipt = self.engine.vault.revoke_clause(
            clause_id="CW-GRIP-101",
            expected_version=1,
            new_edition_id="SOP-CW-2026-R3",
            issued_by="safety_director",
            note="临时暂停T826碟簧旧扭矩标准",
        )
        self.assertEqual(set(rev_receipt.broadcast.targets_cleared.keys()), {
            "license_acl_pruner",
            "ropeway_rev_resolver",
            "cable_cite_ledger",
        })

        after = self.engine.ask(
            query="T826抱索器碟形弹簧预紧扭矩",
            credential=self.senior,
            station_id="SUMMIT_ST",
            query_time_utc="2026-06-15T08:01:00Z",
        )
        self.assertNotIn("CW-GRIP-101", after["cited_clauses"])
        self.assertEqual(after["edition_id"], "SOP-CW-2026-R3")

    def test_offline_evaluation_reports_zero_leakage(self) -> None:
        root = Path(__file__).resolve().parents[1]
        sample_dir = root / "sample_data"
        rev_eval = json.loads((sample_dir / "revision_cycles_and_eval.json").read_text(encoding="utf-8"))
        acl_doc = json.loads((sample_dir / "technician_acl_dirty.json").read_text(encoding="utf-8"))
        techs = {
            row["tech_id"]: TechnicianCredential(
                tech_id=row["tech_id"],
                name=row["name"],
                cert_no=row["cert_no"],
                role_level=row["role_level"],
                endorsed_stations=tuple(row["endorsed_stations"]),
                endorsed_subsystems=tuple(row["endorsed_subsystems"]),
                valid_from=row["valid_from"],
                valid_until=row["valid_until"],
                suspended=bool(row.get("suspended", False)),
            )
            for row in acl_doc["technicians"]
        }
        report = self.engine.evaluate_cases(
            cases=rev_eval["eval_cases"],
            technicians_by_id=techs,
            station_id="SUMMIT_ST",
            query_time_utc=acl_doc["query_time_utc"],
        )
        self.assertEqual(report.zero_leakage_rate, 1.0)
        self.assertEqual(report.leakage_incidents, 0)
        self.assertEqual(report.ood_f1, 1.0)

    def test_cli_demo_and_degraded_workflows(self) -> None:
        demo_out = run_demo()
        self.assertEqual(demo_out["decision_status"], "ISSUED")
        self.assertTrue(demo_out["ledger_chain_valid"])
        self.assertGreater(demo_out["snapshot_bytes"], 50)

        deg_out = run_degraded()
        self.assertEqual(deg_out["expired_cert_status"], "ACL_DENIED")
        self.assertEqual(deg_out["expired_cert_reason"], "CERT_EXPIRED")
        self.assertEqual(deg_out["ood_decision"], "REFUSED")
        self.assertTrue(deg_out["stale_optimistic_lock_rejected"])
        self.assertEqual(deg_out["eval_zero_leakage_rate"], 1.0)

    def test_http_server_healthz_ask_and_stale_publish_conflict(self) -> None:
        server = create_http_server(host="127.0.0.1", port=0, engine=self.engine)
        port = server.server_address[1]
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            with urllib.request.urlopen(f"http://127.0.0.1:{port}/healthz", timeout=3) as resp:
                health = json.loads(resp.read().decode("utf-8"))
                self.assertEqual(health["status"], "ok")

            req = urllib.request.Request(
                f"http://127.0.0.1:{port}/api/rag/ask",
                data=json.dumps({
                    "query": "运载索钢丝绳断丝和捻距减缩怎么判定？",
                    "station_id": "SUMMIT_ST",
                    "query_time_utc": "2026-06-15T08:00:00Z",
                    "credential": {
                        "tech_id": "TECH-SR-03",
                        "name": "王川",
                        "cert_no": "TS-ROPE-SR-0109",
                        "role_level": "SENIOR_TECH",
                        "endorsed_stations": ["SUMMIT_ST"],
                        "endorsed_subsystems": ["WIRE_ROPE"],
                        "valid_from": "2025-01-01T00:00:00Z",
                        "valid_until": "2028-01-01T00:00:00Z",
                    },
                }).encode("utf-8"),
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=3) as resp:
                ask_data = json.loads(resp.read().decode("utf-8"))
                self.assertEqual(ask_data["decision_status"], "ISSUED")
                self.assertIn("CW-ROPE-201", ask_data["cited_clauses"])

            stale_req = urllib.request.Request(
                f"http://127.0.0.1:{port}/api/editions/publish",
                data=json.dumps({
                    "edition_id": "SOP-STALE",
                    "expected_version": 0,
                    "issued_by": "test_api",
                }).encode("utf-8"),
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with self.assertRaises(urllib.error.HTTPError) as err_ctx:
                urllib.request.urlopen(stale_req, timeout=3)
            self.assertEqual(err_ctx.exception.code, 409)
        finally:
            server.shutdown()
            server.server_close()


if __name__ == "__main__":
    unittest.main()
