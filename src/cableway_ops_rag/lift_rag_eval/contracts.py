"""Data contracts for offline cableway RAG evaluation with empty-hit and leakage guards."""

from __future__ import annotations

from dataclasses import dataclass, field


@dataclass(frozen=True)
class EvalCase:
    """Single labeled offline benchmark case."""

    case_id: str
    tech_id: str
    query: str
    expected_clauses: tuple[str, ...]
    forbidden_clauses: tuple[str, ...]
    is_ood: bool = False


@dataclass(frozen=True)
class EvalPrediction:
    """Observed RAG system response for an evaluation case."""

    case_id: str
    retrieved_clauses: tuple[str, ...]
    cited_clauses: tuple[str, ...]
    total_sentences: int
    verified_sentences: int
    predicted_ood: bool
    decision_status: str


@dataclass(frozen=True)
class EvalCaseResult:
    """Per-case evaluation metrics and edge-case status flags."""

    case_id: str
    recall_at_k: float | None
    recall_status: str
    traceability_rate: float | None
    traceability_status: str
    leakage_detected: bool
    leaked_clauses: tuple[str, ...]
    ood_match: bool


@dataclass(frozen=True)
class EvalReport:
    """Aggregated offline evaluation metrics with explicit empty-set diagnostics."""

    total_cases: int
    computable_recall_cases: int
    empty_relevant_cases: int
    zero_hit_cases: int
    no_sentence_cases: int
    mean_recall_at_k: float
    mean_traceability_rate: float
    zero_leakage_rate: float
    leakage_incidents: int
    ood_precision: float
    ood_recall: float
    ood_f1: float
    status_code: str
    case_results: tuple[EvalCaseResult, ...] = field(default_factory=tuple)

    def to_dict(self) -> dict[str, object]:
        return {
            "total_cases": self.total_cases,
            "computable_recall_cases": self.computable_recall_cases,
            "empty_relevant_cases": self.empty_relevant_cases,
            "zero_hit_cases": self.zero_hit_cases,
            "no_sentence_cases": self.no_sentence_cases,
            "mean_recall_at_k": self.mean_recall_at_k,
            "mean_traceability_rate": self.mean_traceability_rate,
            "zero_leakage_rate": self.zero_leakage_rate,
            "leakage_incidents": self.leakage_incidents,
            "ood_precision": self.ood_precision,
            "ood_recall": self.ood_recall,
            "ood_f1": self.ood_f1,
            "status_code": self.status_code,
        }
