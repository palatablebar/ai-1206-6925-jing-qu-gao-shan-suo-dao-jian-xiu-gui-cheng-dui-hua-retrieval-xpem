"""Sentence-level citation grounding verification and Helmholtz free-energy OOD guard."""

from .contracts import (
    GroundedChecklistItem,
    GroundingReport,
    OodAssessment,
)
from .service import (
    LiftGroundChecker,
    compute_ece,
    helmholtz_free_energy,
    temperature_scaled_softmax,
)

__all__ = [
    "GroundedChecklistItem",
    "GroundingReport",
    "LiftGroundChecker",
    "OodAssessment",
    "compute_ece",
    "helmholtz_free_energy",
    "temperature_scaled_softmax",
]
