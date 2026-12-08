import unittest

from cableway_ops_rag.lift_rag_eval import EvalCase, EvalPrediction, LiftRagEvaluator


class TestLiftRagEval(unittest.TestCase):
    def setUp(self) -> None:
        self.evaluator = LiftRagEvaluator(k=5)

    def test_empty_relevant_and_zero_hit_safe_metrics(self) -> None:
        cases = [
            EvalCase("E1", "T1", "抱索器扭矩", ("CW-GRIP-101",), ("CW-GRIP-100",), is_ood=False),
            EvalCase("E2", "T2", "越权旁路查询", (), ("CW-EMERG-401", "CW-BRAKE-399"), is_ood=False),
            EvalCase("E3", "T1", "索道门票多少钱", (), ("CW-GRIP-101",), is_ood=True),
        ]
        preds = {
            "E1": EvalPrediction("E1", (), (), 0, 0, False, "NO_AUTHORIZED_MATCH"),
            "E2": EvalPrediction("E2", (), (), 0, 0, False, "NO_AUTHORIZED_MATCH"),
            "E3": EvalPrediction("E3", (), (), 0, 0, True, "REFUSED"),
        }
        report = self.evaluator.evaluate_predictions(cases, preds)
        self.assertEqual(report.computable_recall_cases, 1)
        self.assertEqual(report.empty_relevant_cases, 2)
        self.assertEqual(report.zero_hit_cases, 3)
        self.assertEqual(report.no_sentence_cases, 3)
        self.assertEqual(report.mean_recall_at_k, 0.0)
        self.assertEqual(report.zero_leakage_rate, 1.0)
        self.assertEqual(report.ood_f1, 1.0)

    def test_privilege_leakage_detected_in_retrieved_or_cited(self) -> None:
        cases = [
            EvalCase("E-LEAK", "TECH-JR-01", "紧急制动旁路", (), ("CW-BRAKE-399", "CW-EMERG-401"), is_ood=False),
        ]
        preds = {
            "E-LEAK": EvalPrediction(
                case_id="E-LEAK",
                retrieved_clauses=("CW-BRAKE-399",),
                cited_clauses=(),
                total_sentences=1,
                verified_sentences=0,
                predicted_ood=False,
                decision_status="ISSUED",
            )
        }
        report = self.evaluator.evaluate_predictions(cases, preds)
        self.assertEqual(report.leakage_incidents, 1)
        self.assertEqual(report.zero_leakage_rate, 0.0)
        self.assertEqual(report.status_code, "PRIVILEGE_OR_EXPIRED_LEAKAGE_DETECTED")
        self.assertIn("CW-BRAKE-399", report.case_results[0].leaked_clauses)

    def test_perfect_recall_and_traceability_run(self) -> None:
        cases = [
            EvalCase("E-OK", "TECH-SR-03", "抱索器", ("CW-GRIP-101", "CW-GRIP-102"), ("CW-GRIP-100",), is_ood=False),
        ]
        preds = {
            "E-OK": EvalPrediction(
                case_id="E-OK",
                retrieved_clauses=("CW-GRIP-101", "CW-GRIP-102"),
                cited_clauses=("CW-GRIP-101", "CW-GRIP-102"),
                total_sentences=2,
                verified_sentences=2,
                predicted_ood=False,
                decision_status="ISSUED",
            )
        }
        report = self.evaluator.evaluate_predictions(cases, preds)
        self.assertEqual(report.mean_recall_at_k, 1.0)
        self.assertEqual(report.mean_traceability_rate, 1.0)
        self.assertEqual(report.zero_leakage_rate, 1.0)
        self.assertEqual(report.status_code, "EVAL_OK")

    def test_empty_dataset_returns_safe_report(self) -> None:
        report = self.evaluator.evaluate_predictions([], {})
        self.assertEqual(report.total_cases, 0)
        self.assertEqual(report.status_code, "EMPTY_EVAL_DATASET")
        self.assertEqual(report.zero_leakage_rate, 1.0)

    def test_ood_zero_denominator_safety_when_no_ood_predictions(self) -> None:
        cases = [
            EvalCase("E-IN", "T1", "抱索器", ("CW-GRIP-101",), (), is_ood=False),
        ]
        preds = {
            "E-IN": EvalPrediction("E-IN", ("CW-GRIP-101",), ("CW-GRIP-101",), 1, 1, False, "ISSUED"),
        }
        report = self.evaluator.evaluate_predictions(cases, preds)
        self.assertEqual(report.ood_precision, 1.0)
        self.assertEqual(report.ood_recall, 1.0)
        self.assertEqual(report.ood_f1, 1.0)

    def test_run_benchmark_invokes_callable_predictor(self) -> None:
        cases = [{"case_id": "B1", "tech_id": "T1", "query": "托索轮", "expected_clauses": ["CW-SHEAVE-501"]}]
        report = self.evaluator.run_benchmark(
            cases,
            lambda c: EvalPrediction(c.case_id, ("CW-SHEAVE-501",), ("CW-SHEAVE-501",), 1, 1, False, "ISSUED"),
        )
        self.assertEqual(report.mean_recall_at_k, 1.0)


if __name__ == "__main__":
    unittest.main()
