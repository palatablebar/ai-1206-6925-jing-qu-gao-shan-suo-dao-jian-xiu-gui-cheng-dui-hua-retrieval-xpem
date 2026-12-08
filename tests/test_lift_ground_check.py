import unittest

from cableway_ops_rag.lift_ground_check import (
    LiftGroundChecker,
    compute_ece,
    helmholtz_free_energy,
    temperature_scaled_softmax,
)


class TestLiftGroundCheck(unittest.TestCase):
    def setUp(self) -> None:
        self.checker = LiftGroundChecker(temperature=1.25, ood_free_energy_threshold=-1.45)
        self.auth_clauses = {
            "CW-GRIP-101": {
                "clause_id": "CW-GRIP-101",
                "title": "脱挂抱索器碟形弹簧组预紧与裂纹复检",
                "body": "拆解T826脱挂抱索器前须先释放液压卸载缸残压。复装后以185N·m扭矩十字交叉紧固主压紧螺母。",
            }
        }

    def test_helmholtz_ood_rejection_and_ece_reduction(self) -> None:
        ood_eval = self.checker.assess_ood(
            resolved_query="请问高山索道门票多少钱？山顶餐厅有什么菜？",
            domain_terms=(),
            part_codes=(),
            max_bm25=0.0,
        )
        self.assertTrue(ood_eval.is_ood)
        self.assertEqual(ood_eval.reason_code, "OOD_NON_ROPEWAY_QUERY")
        self.assertGreater(ood_eval.free_energy, self.checker.ood_free_energy_threshold)

        in_domain = self.checker.assess_ood(
            resolved_query="T826抱索器碟形弹簧裂纹检查与185N·m扭矩",
            domain_terms=("抱索器", "碟形弹簧", "扭矩"),
            part_codes=("T826",),
            max_bm25=4.5,
        )
        self.assertFalse(in_domain.is_ood)
        self.assertEqual(in_domain.predicted_intent, "GRIP_INSPECTION")

        # Verify temperature scaling lowers ECE on overconfident logits (50% empirical accuracy)
        logits_batch = [
            [2.0, 1.0, 0.0, 0.0, 0.0],
            [2.0, 1.0, 0.0, 0.0, 0.0],
            [0.0, 2.0, 1.0, 0.0, 0.0],
            [0.0, 2.0, 1.0, 0.0, 0.0],
            [0.0, 0.0, 2.0, 1.0, 0.0],
            [0.0, 0.0, 2.0, 1.0, 0.0],
        ]
        labels = [0, 1, 1, 2, 2, 3]
        ece_uncal = compute_ece(logits_batch, labels, temperature=0.5, num_bins=5)
        ece_cal = compute_ece(logits_batch, labels, temperature=2.5, num_bins=5)
        self.assertLess(ece_cal, ece_uncal)

    def test_extreme_logits_softmax_and_free_energy_stability(self) -> None:
        probs = temperature_scaled_softmax([500.0, -500.0, 498.0], temperature=1.0)
        self.assertAlmostEqual(sum(probs), 1.0, places=6)
        energy = helmholtz_free_energy([500.0, -500.0, 498.0], temperature=1.0)
        self.assertTrue(-505.0 < energy < -499.0)

    def test_sentence_grounding_passes_for_valid_cited_checklist(self) -> None:
        ood = self.checker.assess_ood("抱索器碟簧检查", domain_terms=("抱索器", "碟形弹簧"), max_bm25=3.0)
        sentences = self.checker.synthesize_checklist_sentences(
            [self.auth_clauses["CW-GRIP-101"]],
            edition_id="SOP-R2",
        )
        report = self.checker.verify_checklist_grounding(sentences, self.auth_clauses, "SOP-R2", ood)
        self.assertEqual(report.decision_status, "ISSUED")
        self.assertEqual(report.grounding_ratio, 1.0)
        self.assertEqual(report.rejected_count, 0)

    def test_missing_or_unauthorized_citation_blocks_grounding(self) -> None:
        ood = self.checker.assess_ood("抱索器碟簧检查", domain_terms=("抱索器",), max_bm25=3.0)
        sentences = [
            "拆解T826脱挂抱索器前须释放残压 [CW-BRAKE-399@SOP-R2]",
            "未经引用的操作步骤禁止直接执行",
        ]
        report = self.checker.verify_checklist_grounding(sentences, self.auth_clauses, "SOP-R2", ood)
        self.assertEqual(report.decision_status, "GROUNDING_REJECTED")
        self.assertEqual(report.rejected_count, 2)
        self.assertIn("CW-BRAKE-399", report.blocked_citations)

    def test_stale_edition_citation_rejected(self) -> None:
        ood = self.checker.assess_ood("抱索器碟簧检查", domain_terms=("抱索器",), max_bm25=3.0)
        sentences = ["拆解T826脱挂抱索器前须先释放液压卸载缸残压 [CW-GRIP-101@SOP-OLD]"]
        report = self.checker.verify_checklist_grounding(sentences, self.auth_clauses, "SOP-R2", ood)
        self.assertEqual(report.decision_status, "GROUNDING_REJECTED")
        self.assertEqual(report.items[0].reason_code, "STALE_EDITION_CITATION")

    def test_low_lexical_overlap_rejected(self) -> None:
        ood = self.checker.assess_ood("抱索器碟簧检查", domain_terms=("抱索器",), max_bm25=3.0)
        sentences = ["更换餐厅冰柜压缩机与咖啡机清洗液 [CW-GRIP-101@SOP-R2]"]
        report = self.checker.verify_checklist_grounding(sentences, self.auth_clauses, "SOP-R2", ood)
        self.assertEqual(report.decision_status, "GROUNDING_REJECTED")
        self.assertEqual(report.items[0].reason_code, "LOW_PROVENANCE_OVERLAP")


if __name__ == "__main__":
    unittest.main()
