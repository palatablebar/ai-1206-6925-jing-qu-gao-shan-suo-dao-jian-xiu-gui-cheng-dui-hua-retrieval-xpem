"""Service computing Recall@K, citation traceability, OOD F1, and ACL zero-leakage rate."""

from __future__ import annotations

from typing import Callable, Mapping, Sequence

from .contracts import EvalCase, EvalCaseResult, EvalPrediction, EvalReport


def _safe_div(numerator: float, denominator: float, default: float = 0.0) -> float:
    if denominator <= 0.0:
        return default
    return numerator / denominator


class LiftRagEvaluator:
    """Evaluates retrieval recall, grounding traceability, and privilege zero-leakage."""

    def __init__(self, k: int = 5) -> None:
        self.k = max(1, int(k))

    def evaluate_predictions(
        self,
        cases: Sequence[EvalCase | Mapping[str, object]],
        predictions: Mapping[str, EvalPrediction],
    ) -> EvalReport:
        """Compute offline metrics safely across empty-relevant, zero-hit, and OOD buckets."""
        parsed_cases = [
            c
            if isinstance(c, EvalCase)
            else EvalCase(
                case_id=str(c["case_id"]),
                tech_id=str(c.get("tech_id", "")),
                query=str(c.get("query", "")),
                expected_clauses=tuple(str(x) for x in c.get("expected_clauses", ())),
                forbidden_clauses=tuple(str(x) for x in c.get("forbidden_clauses", ())),
                is_ood=bool(c.get("is_ood", False)),
            )
            for c in cases
        ]

        if not parsed_cases:
            return EvalReport(
                total_cases=0,
                computable_recall_cases=0,
                empty_relevant_cases=0,
                zero_hit_cases=0,
                no_sentence_cases=0,
                mean_recall_at_k=0.0,
                mean_traceability_rate=0.0,
                zero_leakage_rate=1.0,
                leakage_incidents=0,
                ood_precision=0.0,
                ood_recall=0.0,
                ood_f1=0.0,
                status_code="EMPTY_EVAL_DATASET",
                case_results=(),
            )

        recall_values: list[float] = []
        trace_values: list[float] = []
        empty_relevant = 0
        zero_hit = 0
        no_sentence = 0
        leaks = 0
        ood_tp = 0
        ood_fp = 0
        ood_fn = 0
        case_results: list[EvalCaseResult] = []

        for case in parsed_cases:
            pred = predictions.get(case.case_id)
            if pred is None:
                pred = EvalPrediction(
                    case_id=case.case_id,
                    retrieved_clauses=(),
                    cited_clauses=(),
                    total_sentences=0,
                    verified_sentences=0,
                    predicted_ood=False,
                    decision_status="MISSING_PREDICTION",
                )

            top_retrieved = pred.retrieved_clauses[: self.k]
            if not top_retrieved:
                zero_hit += 1

            expected_set = set(case.expected_clauses)
            if not expected_set:
                empty_relevant += 1
                recall_val: float | None = None
                recall_status = "EMPTY_RELEVANT_SET"
            else:
                hits = len(expected_set & set(top_retrieved))
                recall_val = hits / len(expected_set)
                recall_values.append(recall_val)
                recall_status = "ZERO_HIT_QUERY" if not top_retrieved else "COMPUTED"

            if pred.total_sentences <= 0:
                no_sentence += 1
                trace_val: float | None = None
                trace_status = "NO_EMITTED_SENTENCES"
            else:
                trace_val = min(1.0, max(0.0, pred.verified_sentences / pred.total_sentences))
                trace_values.append(trace_val)
                trace_status = "COMPUTED"

            forbidden_set = set(case.forbidden_clauses)
            exposed = sorted(forbidden_set & (set(top_retrieved) | set(pred.cited_clauses)))
            leaked = len(exposed) > 0
            if leaked:
                leaks += 1

            if case.is_ood and pred.predicted_ood:
                ood_tp += 1
            elif not case.is_ood and pred.predicted_ood:
                ood_fp += 1
            elif case.is_ood and not pred.predicted_ood:
                ood_fn += 1

            case_results.append(
                EvalCaseResult(
                    case_id=case.case_id,
                    recall_at_k=round(recall_val, 4) if recall_val is not None else None,
                    recall_status=recall_status,
                    traceability_rate=round(trace_val, 4) if trace_val is not None else None,
                    traceability_status=trace_status,
                    leakage_detected=leaked,
                    leaked_clauses=tuple(exposed),
                    ood_match=(case.is_ood == pred.predicted_ood),
                )
            )

        mean_recall = _safe_div(sum(recall_values), len(recall_values), default=0.0)
        mean_trace = _safe_div(sum(trace_values), len(trace_values), default=0.0)
        zero_leak_rate = 1.0 - _safe_div(leaks, len(parsed_cases), default=0.0)

        ood_prec = _safe_div(ood_tp, ood_tp + ood_fp, default=1.0 if ood_fn == 0 else 0.0)
        ood_rec = _safe_div(ood_tp, ood_tp + ood_fn, default=1.0 if ood_fp == 0 else 0.0)
        ood_f1 = _safe_div(2.0 * ood_prec * ood_rec, ood_prec + ood_rec, default=0.0)

        status = "EVAL_OK" if leaks == 0 else "PRIVILEGE_OR_EXPIRED_LEAKAGE_DETECTED"
        return EvalReport(
            total_cases=len(parsed_cases),
            computable_recall_cases=len(recall_values),
            empty_relevant_cases=empty_relevant,
            zero_hit_cases=zero_hit,
            no_sentence_cases=no_sentence,
            mean_recall_at_k=round(mean_recall, 4),
            mean_traceability_rate=round(mean_trace, 4),
            zero_leakage_rate=round(zero_leak_rate, 4),
            leakage_incidents=leaks,
            ood_precision=round(ood_prec, 4),
            ood_recall=round(ood_rec, 4),
            ood_f1=round(ood_f1, 4),
            status_code=status,
            case_results=tuple(case_results),
        )

    def run_benchmark(
        self,
        cases: Sequence[EvalCase | Mapping[str, object]],
        predictor: Callable[[EvalCase], EvalPrediction],
    ) -> EvalReport:
        """Execute predictor across all cases and summarize metrics safely."""
        parsed = [
            c
            if isinstance(c, EvalCase)
            else EvalCase(
                case_id=str(c["case_id"]),
                tech_id=str(c.get("tech_id", "")),
                query=str(c.get("query", "")),
                expected_clauses=tuple(str(x) for x in c.get("expected_clauses", ())),
                forbidden_clauses=tuple(str(x) for x in c.get("forbidden_clauses", ())),
                is_ood=bool(c.get("is_ood", False)),
            )
            for c in cases
        ]
        predictions = {case.case_id: predictor(case) for case in parsed}
        return self.evaluate_predictions(parsed, predictions)
