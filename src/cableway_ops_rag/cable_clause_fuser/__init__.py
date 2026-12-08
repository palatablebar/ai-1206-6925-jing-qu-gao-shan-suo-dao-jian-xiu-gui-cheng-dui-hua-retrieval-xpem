"""BM25 lexical and operating-condition vector RRF scale-invariant fusion."""

from .contracts import (
    ClauseCandidateScore,
    ConditionProfile,
    FusionResponse,
)
from .service import CableClauseFuser, naive_linear_sum_scores

__all__ = [
    "CableClauseFuser",
    "ClauseCandidateScore",
    "ConditionProfile",
    "FusionResponse",
    "naive_linear_sum_scores",
]
