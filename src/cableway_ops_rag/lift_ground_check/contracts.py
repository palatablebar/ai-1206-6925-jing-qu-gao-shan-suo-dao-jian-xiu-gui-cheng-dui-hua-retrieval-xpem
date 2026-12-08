"""Data contracts for Helmholtz free-energy OOD rejection and sentence-level citation grounding."""

from __future__ import annotations

from dataclasses import dataclass, field


@dataclass(frozen=True)
class OodAssessment:
    """Calibrated domain intent confidence and Helmholtz free-energy OOD decision."""

    is_ood: bool
    reason_code: str
    free_energy: float
    free_energy_threshold: float
    max_calibrated_prob: float
    predicted_intent: str
    intent_probs: dict[str, float]
    domain_term_hits: int


@dataclass(frozen=True)
class GroundedChecklistItem:
    """Single actionable maintenance verification step anchored to an active SOP clause."""

    step_index: int
    statement: str
    cited_clause_id: str
    cited_edition_id: str
    overlap_score: float
    verified: bool
    reason_code: str


@dataclass(frozen=True)
class GroundingReport:
    """Sentence-level provenance verification outcome for a maintenance checklist."""

    decision_status: str
    reason_code: str
    grounding_ratio: float
    total_sentences: int
    verified_count: int
    rejected_count: int
    ood_assessment: OodAssessment
    items: tuple[GroundedChecklistItem, ...] = field(default_factory=tuple)
    blocked_citations: tuple[str, ...] = field(default_factory=tuple)
