"""Offline evaluation harness for Recall@K, citation traceability, and zero-leakage rate."""

from .contracts import (
    EvalCase,
    EvalCaseResult,
    EvalPrediction,
    EvalReport,
)
from .service import LiftRagEvaluator

__all__ = [
    "EvalCase",
    "EvalCaseResult",
    "EvalPrediction",
    "EvalReport",
    "LiftRagEvaluator",
]
