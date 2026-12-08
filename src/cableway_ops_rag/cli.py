"""Command-line entrypoint for alpine cableway SOP conversational RAG service."""

from __future__ import annotations

import argparse
import json
import os
import tempfile
from pathlib import Path
from typing import Any, Sequence

from cableway_ops_rag.http_server import create_http_server
from cableway_ops_rag.license_acl_pruner.contracts import TechnicianCredential
from cableway_ops_rag.rag_service import CablewayOpsRagEngine
from cableway_ops_rag.ropeway_edition_vault import (
    EditionPublishRejectedError,
    RopewayEditionVault,
    StaleRevisionError,
)
from cableway_ops_rag.wal_storage import WalDatabase


def _project_root() -> Path:
    return Path(__file__).resolve().parents[2]


def _load_technicians(sample_dir: Path) -> dict[str, TechnicianCredential]:
    acl_doc = json.loads((sample_dir / "technician_acl_dirty.json").read_text(encoding="utf-8"))
    techs: dict[str, TechnicianCredential] = {}
    for row in acl_doc["technicians"]:
        techs[str(row["tech_id"])] = TechnicianCredential(
            tech_id=str(row["tech_id"]),
            name=str(row["name"]),
            cert_no=str(row["cert_no"]),
            role_level=str(row["role_level"]),
            endorsed_stations=tuple(str(s) for s in row["endorsed_stations"]),
            endorsed_subsystems=tuple(str(s) for s in row["endorsed_subsystems"]),
            valid_from=str(row["valid_from"]),
            valid_until=str(row["valid_until"]),
            suspended=bool(row.get("suspended", False)),
        )
    return techs


def run_demo(db_path: str | None = None) -> dict[str, Any]:
    """Run clean multi-turn technician query, ledger verification, and atomic snapshot export."""
    root = _project_root()
    sample_dir = root / "sample_data"
    with tempfile.TemporaryDirectory(prefix="cw_demo_") as tmpdir:
        resolved_db = db_path or str(Path(tmpdir) / "demo.sqlite3")
        export_path = str(Path(tmpdir) / "ledger_snapshot.json")
        engine = CablewayOpsRagEngine(db_path=resolved_db, ledger_export_path=export_path)
        techs = _load_technicians(sample_dir)
        dialogs = json.loads((sample_dir / "dirty_dialog_queries.json").read_text(encoding="utf-8"))

        senior = techs["TECH-SR-03"]
        first_case = dialogs[0]
        result = engine.ask(
            query=first_case["query"],
            credential=senior,
            station_id="SUMMIT_ST",
            query_time_utc="2026-06-15T08:00:00Z",
            turns=first_case["turns"],
            condition=first_case["condition"],
        )
        export_receipt = engine.ledger.export_snapshot(export_path)
        chain_status = engine.ledger.verify_chain()
        return {
            "mode": "demo",
            "decision_status": result["decision_status"],
            "reason_code": result["reason_code"],
            "cited_clauses": result["cited_clauses"],
            "checklist": result["checklist"],
            "stripped_zero_width": result["lexed_query"]["stripped_zero_width_count"],
            "ledger_chain_valid": chain_status.valid,
            "snapshot_bytes": export_receipt.bytes_written,
        }


def run_degraded(db_path: str | None = None) -> dict[str, Any]:
    """Exercise dirty inputs, expired certs, revision cycles, OOD queries, and stale edition locks."""
    root = _project_root()
    sample_dir = root / "sample_data"
    with tempfile.TemporaryDirectory(prefix="cw_degraded_") as tmpdir:
        resolved_db = db_path or str(Path(tmpdir) / "degraded.sqlite3")
        engine = CablewayOpsRagEngine(db_path=resolved_db)
        techs = _load_technicians(sample_dir)
        acl_doc = json.loads((sample_dir / "technician_acl_dirty.json").read_text(encoding="utf-8"))
        dialogs = json.loads((sample_dir / "dirty_dialog_queries.json").read_text(encoding="utf-8"))
        rev_eval = json.loads((sample_dir / "revision_cycles_and_eval.json").read_text(encoding="utf-8"))

        # 1. Expired technician at exact half-open boundary [start, end)
        expired_tech = techs["TECH-EXP-02"]
        expired_res = engine.ask(
            query=dialogs[0]["query"],
            credential=expired_tech,
            station_id="SUMMIT_ST",
            query_time_utc=acl_doc["query_time_utc"],
            turns=dialogs[0]["turns"],
        )

        # 2. Overlapping ACL policy windows detection
        overlaps = engine.acl_pruner.detect_window_overlaps(acl_doc["overlapping_policy_windows"])

        # 3. OOD tourist query rejection
        ood_res = engine.ask(
            query=dialogs[2]["query"],
            credential=techs["TECH-SR-03"],
            station_id="SUMMIT_ST",
            query_time_utc=acl_doc["query_time_utc"],
        )

        # 4. Cyclic revision graph Tarjan SCC resolution
        cyclic_res = engine.rev_resolver.resolve_revisions(
            clauses=rev_eval["cyclic_clauses"],
            edition_id="SOP-CYCLIC-TEST",
            config_hash="cyclic-test-hash",
            strict_cycles=False,
        )

        # 5. Stale optimistic lock rejection + live invalidation broadcast
        stale_rejected = False
        try:
            engine.vault.publish_edition(
                edition_id="SOP-STALE-99",
                expected_version=0,
                clauses=engine.seed_sops["clauses"],
                policy=engine.policy_data,
                issued_by="stale_operator",
            )
        except StaleRevisionError:
            stale_rejected = True

        # 5b. New draft forming a revision cycle must fail and retain the old edition
        pre_cycle_version = engine.vault.get_active_edition().version
        cyclic_publish_rejected = False
        try:
            engine.vault.publish_edition(
                edition_id="SOP-CYCLIC-DRAFT",
                expected_version=pre_cycle_version,
                clauses=rev_eval["cyclic_clauses"],
                policy=engine.policy_data,
                issued_by="degraded_probe",
            )
        except EditionPublishRejectedError:
            cyclic_publish_rejected = True
        cycle_retained_version = engine.vault.get_active_edition().version

        # 5c. New draft with overlapping same-subsystem ACL windows must also fail
        overlap_policy = dict(engine.policy_data)
        overlap_policy["acl_policy_windows"] = acl_doc["overlapping_policy_windows"]
        overlap_publish_rejected = False
        try:
            engine.vault.publish_edition(
                edition_id="SOP-OVERLAP-DRAFT",
                expected_version=pre_cycle_version,
                clauses=engine.seed_sops["clauses"],
                policy=overlap_policy,
                issued_by="degraded_probe",
            )
        except EditionPublishRejectedError:
            overlap_publish_rejected = True

        # 5d. Legacy effective edition carrying a revision cycle: receipt adjudicates
        # and records every cycle member without dropping any record.
        legacy_db = WalDatabase(Path(tmpdir) / "legacy_cyclic.sqlite3")
        legacy_vault = RopewayEditionVault(legacy_db)
        legacy_vault.bootstrap_seed(
            edition_id="SOP-LEGACY-CYCLIC",
            clauses=rev_eval["cyclic_clauses"],
            policy=engine.policy_data,
            issued_by="degraded_probe",
            note="Legacy effective edition with revision cycle",
        )
        legacy_receipt = legacy_vault.current_queryable_receipt()
        legacy_cycle_member_count = sum(len(rec.scc_members) for rec in legacy_receipt.cycle_records)

        # 6. Offline eval with empty-relevant and OOD cases
        eval_report = engine.evaluate_cases(
            cases=rev_eval["eval_cases"],
            technicians_by_id=techs,
            station_id="SUMMIT_ST",
            query_time_utc=acl_doc["query_time_utc"],
        )

        return {
            "mode": "degraded",
            "expired_cert_status": expired_res["decision_status"],
            "expired_cert_reason": expired_res["reason_code"],
            "detected_policy_overlaps": len(overlaps),
            "ood_decision": ood_res["decision_status"],
            "ood_reason": ood_res["reason_code"],
            "cycle_count_broken": len(cyclic_res.cycle_diagnostics),
            "stale_optimistic_lock_rejected": stale_rejected,
            "cyclic_publish_rejected": cyclic_publish_rejected,
            "cyclic_publish_retained_version": cycle_retained_version,
            "overlap_publish_rejected": overlap_publish_rejected,
            "legacy_cycle_records": len(legacy_receipt.cycle_records),
            "legacy_cycle_members_recorded": legacy_cycle_member_count,
            "legacy_receipt_queryable": [c.clause_id for c in legacy_receipt.queryable_clauses],
            "eval_zero_leakage_rate": eval_report.zero_leakage_rate,
            "eval_empty_relevant_cases": eval_report.empty_relevant_cases,
        }


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="cableway-ops-rag")
    sub = parser.add_subparsers(dest="command", required=True)

    serve_p = sub.add_parser("serve", help="Start standard-library HTTP API server")
    serve_p.add_argument("--host", default=os.environ.get("CABLEWAY_RAG_HOST", "0.0.0.0"))
    serve_p.add_argument("--port", type=int, default=int(os.environ.get("CABLEWAY_RAG_PORT", "8000")))
    serve_p.add_argument("--db-path", default=None)

    demo_p = sub.add_parser("demo", help="Run clean alpine cableway maintenance demo")
    demo_p.add_argument("--db-path", default=None)

    deg_p = sub.add_parser("degraded", help="Run dirty-data and failure-guard verification")
    deg_p.add_argument("--db-path", default=None)

    ask_p = sub.add_parser("ask", help="Run single technician maintenance query")
    ask_p.add_argument("--tech-id", required=True)
    ask_p.add_argument("--station-id", default="SUMMIT_ST")
    ask_p.add_argument("--query", required=True)
    ask_p.add_argument("--query-time", default="2026-06-15T08:00:00Z")
    ask_p.add_argument("--db-path", default=None)

    eval_p = sub.add_parser("eval", help="Run offline benchmark evaluation")
    eval_p.add_argument("--db-path", default=None)

    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    if args.command == "serve":
        engine = CablewayOpsRagEngine(db_path=args.db_path)
        server = create_http_server(host=args.host, port=args.port, engine=engine)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass
        finally:
            server.server_close()
        return 0

    if args.command == "demo":
        print(json.dumps(run_demo(db_path=args.db_path), ensure_ascii=False, indent=2))
        return 0

    if args.command == "degraded":
        print(json.dumps(run_degraded(db_path=args.db_path), ensure_ascii=False, indent=2))
        return 0

    if args.command == "ask":
        sample_dir = _project_root() / "sample_data"
        techs = _load_technicians(sample_dir)
        if args.tech_id not in techs:
            raise SystemExit(f"Unknown technician id: {args.tech_id}")
        with tempfile.TemporaryDirectory(prefix="cw_ask_") as tmpdir:
            engine = CablewayOpsRagEngine(db_path=args.db_path or str(Path(tmpdir) / "ask.sqlite3"))
            res = engine.ask(
                query=args.query,
                credential=techs[args.tech_id],
                station_id=args.station_id,
                query_time_utc=args.query_time,
            )
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0

    if args.command == "eval":
        sample_dir = _project_root() / "sample_data"
        techs = _load_technicians(sample_dir)
        rev_eval = json.loads((sample_dir / "revision_cycles_and_eval.json").read_text(encoding="utf-8"))
        with tempfile.TemporaryDirectory(prefix="cw_eval_") as tmpdir:
            engine = CablewayOpsRagEngine(db_path=args.db_path or str(Path(tmpdir) / "eval.sqlite3"))
            report = engine.evaluate_cases(cases=rev_eval["eval_cases"], technicians_by_id=techs)
        print(json.dumps(report.to_dict(), ensure_ascii=False, indent=2))
        return 0

    return 1


if __name__ == "__main__":
    raise SystemExit(main())
