"""Data contracts for hybrid BM25 and cableway operating-condition RRF retrieval."""

from __future__ import annotations

from dataclasses import dataclass, field


@dataclass(frozen=True)
class ConditionProfile:
    """Alpine ropeway operating condition telemetry vector."""

    wind_speed_mps: float = 8.0
    ambient_temp_c: float = 0.0
    line_load_ratio: float = 0.65
    icing_risk: float = 0.2
    altitude_m: float = 2800.0

    def as_scaled_vector(self) -> tuple[float, float, float, float, float]:
        """Project telemetry onto comparable dimensionless coordinates."""
        return (
            self.wind_speed_mps / 25.0,
            (self.ambient_temp_c + 30.0) / 60.0,
            self.line_load_ratio,
            self.icing_risk,
            self.altitude_m / 4500.0,
        )

    @classmethod
    def from_mapping(cls, raw: dict[str, object] | None) -> "ConditionProfile":
        if not raw:
            return cls()
        return cls(
            wind_speed_mps=float(raw.get("wind_speed_mps", 8.0)),
            ambient_temp_c=float(raw.get("ambient_temp_c", 0.0)),
            line_load_ratio=float(raw.get("line_load_ratio", 0.65)),
            icing_risk=float(raw.get("icing_risk", 0.2)),
            altitude_m=float(raw.get("altitude_m", 2800.0)),
        )


@dataclass(frozen=True)
class ClauseCandidateScore:
    """Per-clause multi-channel retrieval score and deterministic RRF rank."""

    clause_id: str
    title: str
    subsystem: str
    bm25_raw: float
    bm25_rank: int
    condition_cosine: float
    condition_rank: int
    ips_weight: float
    rrf_score: float
    final_rank: int
    matched_terms: tuple[str, ...] = field(default_factory=tuple)


@dataclass(frozen=True)
class FusionResponse:
    """Result of scale-invariant RRF fusion over ACL-eligible active clauses."""

    status_code: str
    top_k: int
    eligible_count: int
    candidates: tuple[ClauseCandidateScore, ...]
    bm25_scale_factor: float = 1.0
    condition_scale_factor: float = 1.0
