"""End-to-end orchestrator wiring the 8 cableway maintenance RAG subsystems."""

from __future__ import annotations

import json
import os
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Mapping, Sequence

from cableway_ops_rag.cable_cite_ledger.service import CableCiteLedger
from cableway_ops_rag.cable_clause_fuser.contracts import ConditionProfile
from cableway_ops_rag.cable_clause_fuser.service import CableClauseFuser
from cableway_ops_rag.grip_dialog_lexer.contracts import DialogTurn
from cableway_ops_rag.grip_dialog_lexer.service import GripDialogLexer
from cableway_ops_rag.license_acl_pruner.contracts import TechnicianCredential
from cableway_ops_rag.license_acl_pruner.service import LicenseAclPruner
from cableway_ops_rag.lift_ground_check.service import LiftGroundChecker
from cableway_ops_rag.lift_rag_eval.contracts import EvalCase, EvalPrediction, EvalReport
from cableway_ops_rag.lift_rag_eval.service import LiftRagEvaluator
from cableway_ops_rag.ropeway_edition_vault.service import RopewayEditionVault
from cableway_ops_rag.ropeway_rev_resolver.service import RopewayRevResolver
from cableway_ops_rag.wal_storage import WalDatabase


def _default_project_root() -> Path:
    return Path(__file__).resolve().parents[2]


class CablewayOpsRagEngine:
    """Coordinates query lexing, pre-retrieval ACL pruning, DAG resolution, RRF fusion, grounding, and ledger."""

    def __init__(
        self,
        db_path: str | Path | None = None,
        policy_path: str | Path | None = None,
        sops_path: str | Path | None = None,
        ledger_export_path: str | Path | None = None,
    ) -> None:
        root = _default_project_root()
        resolved_db = Path(
            db_path or os.environ.get("CABLEWAY_RAG_DB_PATH", "/tmp/cableway_ops_rag.sqlite3")
        )
        self.policy_path = Path(
            policy_path or os.environ.get("CABLEWAY_RAG_POLICY_PATH", str(root / "configs/ropeway_rag_policy.json"))
        )
        self.sops_path = Path(
            sops_path or os.environ.get("CABLEWAY_RAG_SOPS_PATH", str(root / "configs/cableway_sops_seed.json"))
        )
        self.ledger_export_path = Path(
            ledger_export_path
            or os.environ.get("CABLEWAY_RAG_LEDGER_EXPORT", "/tmp/cableway_cite_ledger.json")
        )

        self.policy_data = json.loads(self.policy_path.read_text(encoding="utf-8"))
        self.seed_sops = json.loads(self.sops_path.read_text(encoding="utf-8"))

        self.db = WalDatabase(resolved_db)
        self.lexer = GripDialogLexer()
        self.acl_pruner = LicenseAclPruner(role_hierarchy=self.policy_data.get("role_hierarchy"))
        self.rev_resolver = RopewayRevResolver()

        ret_cfg = self.policy_data.get("retrieval", {})
        self.fuser = CableClauseFuser(
            bm25_k1=float(ret_cfg.get("bm25_k1", 1.5)),
            bm25_b=float(ret_cfg.get("bm25_b", 0.75)),
            rrf_k=int(ret_cfg.get("rrf_k", 60)),
            bm25_weight=float(ret_cfg.get("bm25_weight", 1.0)),
            condition_weight=float(ret_cfg.get("condition_vec_weight", 1.0)),
            ips_gamma=float(ret_cfg.get("ips_gamma", 0.35)),
        )

        ood_cfg = self.policy_data.get("grounding_and_ood", {})
        self.ground_checker = LiftGroundChecker(
            temperature=float(ood_cfg.get("temperature", 1.25)),
            ood_free_energy_threshold=float(ood_cfg.get("ood_free_energy_threshold", -1.45)),
            min_domain_token_hits=int(ood_cfg.get("min_domain_token_hits", 1)),
            min_sentence_overlap=float(ood_cfg.get("min_sentence_overlap", 0.15)),
        )
        self.ledger = CableCiteLedger(self.db)
        self.vault = RopewayEditionVault(
            self.db,
            acl_pruner=self.acl_pruner,
            rev_resolver=self.rev_resolver,
            cite_ledger=self.ledger,
        )
        self.evaluator = LiftRagEvaluator(k=int(ret_cfg.get("top_k", 5)))

        self.vault.bootstrap_seed(
            edition_id=str(self.seed_sops.get("edition_id", "SOP-CW-2026-R2")),
            clauses=self.seed_sops.get("clauses", []),
            policy=self.policy_data,
            issued_by="seed_loader",
            note="Initial alpine cableway maintenance SOP seed",
        )

    def health_summary(self) -> dict[str, Any]:
        """Return active SOP edition metadata and ledger chain integrity."""
        active = self.vault.get_active_edition()
        chain = self.ledger.verify_chain()
        return {
            "status": "ok",
            "service": "cableway_ops_rag",
            "active_edition_id": active.edition_id,
            "active_version": active.version,
            "config_hash": active.config_hash,
            "clause_count": len(active.clauses),
            "ledger_entries": chain.checked_count,
            "ledger_chain_valid": chain.valid,
        }

    def ask(
        self,
        query: str,
        credential: TechnicianCredential,
        station_id: str,
        query_time_utc: str | None = None,
        turns: Sequence[DialogTurn | Mapping[str, str]] = (),
        condition: ConditionProfile | Mapping[str, Any] | None = None,
        top_k: int = 5,
        record_ledger: bool = True,
    ) -> dict[str, Any]:
        """Run full ACL-pruned, revision-resolved, citation-grounded maintenance query pipeline."""
        q_time = query_time_utc or datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        active = self.vault.get_active_edition()

        # 1. Lexer cleaning & offset preservation
        lexed = self.lexer.lex_query(query, turns=turns)

        # 2. Revision graph DAG resolution & revoked/superseded blocking
        rev_res = self.rev_resolver.resolve_revisions(
            clauses=active.clauses,
            edition_id=active.edition_id,
            config_hash=active.config_hash,
            strict_cycles=False,
        )
        active_clause_ids = set(rev_res.active_clause_ids)
        active_clauses = [c for c in active.clauses if str(c.get("clause_id")) in active_clause_ids]

        # 3. Pre-retrieval certified-role ACL pruning on active clauses only
        policy_windows = active.policy.get("acl_policy_windows", [])
        acl_res = self.acl_pruner.prune_clauses(
            clauses=active_clauses,
            credential=credential,
            station_id=station_id,
            query_time_utc=q_time,
            edition_id=active.edition_id,
            config_hash=active.config_hash,
            policy_windows=policy_windows,
        )
        eligible_set = set(acl_res.eligible_clause_ids)
        eligible_clauses = [c for c in active_clauses if str(c.get("clause_id")) in eligible_set]
        eligible_map = {str(c["clause_id"]): c for c in eligible_clauses}

        # 4. Hybrid BM25 + operating condition RRF retrieval strictly inside eligible pool
        fusion = self.fuser.fuse(
            eligible_clauses=eligible_clauses,
            query_text=lexed.resolved_query,
            query_domain_terms=lexed.domain_terms,
            query_part_codes=lexed.part_codes,
            query_condition=condition,
            top_k=top_k,
        )
        max_bm25 = max((c.bm25_raw for c in fusion.candidates), default=0.0)

        # 5. Helmholtz free-energy OOD check & sentence-level grounding
        ood = self.ground_checker.assess_ood(
            resolved_query=lexed.resolved_query,
            domain_terms=lexed.domain_terms,
            part_codes=lexed.part_codes,
            max_bm25=max_bm25,
        )
        if not acl_res.credential_valid:
            # Credential invalid takes explicit precedence
            checklist_sentences: list[str] = []
            grounding = self.ground_checker.verify_checklist_grounding(
                sentences=checklist_sentences,
                authorized_active_clauses=eligible_map,
                edition_id=active.edition_id,
                ood_assessment=ood,
            )
            decision_status = "ACL_DENIED"
            reason_code = acl_res.credential_status_code
        elif ood.is_ood:
            checklist_sentences = []
            grounding = self.ground_checker.verify_checklist_grounding(
                sentences=checklist_sentences,
                authorized_active_clauses=eligible_map,
                edition_id=active.edition_id,
                ood_assessment=ood,
            )
            decision_status = grounding.decision_status
            reason_code = grounding.reason_code
        elif not eligible_clauses or fusion.status_code == "ZERO_LEXICAL_MATCH":
            checklist_sentences = []
            grounding = self.ground_checker.verify_checklist_grounding(
                sentences=checklist_sentences,
                authorized_active_clauses=eligible_map,
                edition_id=active.edition_id,
                ood_assessment=ood,
            )
            decision_status = "NO_AUTHORIZED_MATCH"
            reason_code = (
                "ACL_PRUNED_ALL_CANDIDATES" if not eligible_clauses else "ZERO_LEXICAL_MATCH_IN_ELIGIBLE_POOL"
            )
        else:
            positive_hits = [
                eligible_map[cand.clause_id]
                for cand in fusion.candidates
                if cand.bm25_raw > 0.0 and cand.clause_id in eligible_map
            ]
            checklist_sentences = self.ground_checker.synthesize_checklist_sentences(
                top_clauses=positive_hits,
                edition_id=active.edition_id,
                max_steps=3,
            )
            grounding = self.ground_checker.verify_checklist_grounding(
                sentences=checklist_sentences,
                authorized_active_clauses=eligible_map,
                edition_id=active.edition_id,
                ood_assessment=ood,
            )
            decision_status = grounding.decision_status
            reason_code = grounding.reason_code

        cited_ids = tuple(
            dict.fromkeys(item.cited_clause_id for item in grounding.items if item.verified and item.cited_clause_id)
        )
        checklist_lines = tuple(item.statement for item in grounding.items if item.verified)

        ledger_entry = None
        if record_ledger:
            entry_id = f"CHK-{uuid.uuid4().hex[:12].upper()}"
            ledger_entry = self.ledger.append_receipt(
                entry_id=entry_id,
                edition_id=active.edition_id,
                config_hash=active.config_hash,
                tech_id=credential.tech_id,
                role_level=credential.role_level,
                station_id=station_id,
                query_text=lexed.resolved_query,
                decision_status=decision_status,
                reason_code=reason_code,
                cited_clauses=cited_ids,
                checklist_lines=checklist_lines,
                recorded_at_utc=q_time,
            )

        return {
            "edition_id": active.edition_id,
            "version": active.version,
            "config_hash": active.config_hash,
            "decision_status": decision_status,
            "reason_code": reason_code,
            "lexed_query": {
                "raw_query": lexed.raw_query,
                "normalized_query": lexed.normalized_query,
                "resolved_query": lexed.resolved_query,
                "stripped_zero_width_count": lexed.stripped_zero_width_count,
                "domain_terms": list(lexed.domain_terms),
                "part_codes": list(lexed.part_codes),
                "token_count": len(lexed.tokens),
            },
            "acl_summary": {
                "credential_valid": acl_res.credential_valid,
                "credential_status_code": acl_res.credential_status_code,
                "eligible_clause_ids": list(acl_res.eligible_clause_ids),
                "denied_count": len(acl_res.denied_decisions),
                "denied_clauses": [
                    {"clause_id": d.clause_id, "reason_code": d.reason_code}
                    for d in acl_res.denied_decisions
                ],
            },
            "revision_summary": {
                "is_dag_clean": rev_res.is_dag_clean,
                "active_clause_ids": list(rev_res.active_clause_ids),
                "blocked_clauses": [
                    {"clause_id": b.clause_id, "status": b.status, "reason_code": b.reason_code}
                    for b in rev_res.blocked_clauses
                ],
            },
            "retrieved_clauses": [
                {
                    "clause_id": c.clause_id,
                    "title": c.title,
                    "bm25_raw": round(c.bm25_raw, 4),
                    "condition_cosine": round(c.condition_cosine, 4),
                    "rrf_score": round(c.rrf_score, 6),
                    "final_rank": c.final_rank,
                }
                for c in fusion.candidates
                if c.bm25_raw > 0.0
            ],
            "ood_assessment": {
                "is_ood": ood.is_ood,
                "reason_code": ood.reason_code,
                "free_energy": ood.free_energy,
                "threshold": ood.free_energy_threshold,
                "predicted_intent": ood.predicted_intent,
                "max_calibrated_prob": ood.max_calibrated_prob,
            },
            "checklist": list(checklist_lines),
            "cited_clauses": list(cited_ids),
            "grounding_ratio": grounding.grounding_ratio,
            "ledger_entry_hash": ledger_entry.entry_hash if ledger_entry else None,
        }

    def evaluate_cases(
        self,
        cases: Sequence[Mapping[str, Any]],
        technicians_by_id: Mapping[str, TechnicianCredential],
        station_id: str = "SUMMIT_ST",
        query_time_utc: str = "2026-06-15T08:00:00Z",
    ) -> EvalReport:
        """Run offline RAG evaluation across benchmark cases using live engine predictions."""

        def _predict(case: EvalCase) -> EvalPrediction:
            cred = technicians_by_id[case.tech_id]
            res = self.ask(
                query=case.query,
                credential=cred,
                station_id=station_id,
                query_time_utc=query_time_utc,
                record_ledger=False,
            )
            retrieved = tuple(item["clause_id"] for item in res["retrieved_clauses"])
            cited = tuple(res["cited_clauses"])
            total_sent = len(res["checklist"])
            verified_sent = total_sent if res["decision_status"] == "ISSUED" else 0
            return EvalPrediction(
                case_id=case.case_id,
                retrieved_clauses=retrieved,
                cited_clauses=cited,
                total_sentences=total_sent,
                verified_sentences=verified_sent,
                predicted_ood=bool(res["ood_assessment"]["is_ood"]),
                decision_status=str(res["decision_status"]),
            )

        return self.evaluator.run_benchmark(cases, _predict)
