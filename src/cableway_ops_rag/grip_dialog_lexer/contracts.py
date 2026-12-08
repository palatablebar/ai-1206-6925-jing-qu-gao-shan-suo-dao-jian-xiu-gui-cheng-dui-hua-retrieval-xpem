"""Data contracts for multi-turn cableway inspection query lexing and offset mapping."""

from __future__ import annotations

from dataclasses import dataclass, field


@dataclass(frozen=True)
class DialogTurn:
    """Single historical conversation turn submitted by technician or assistant."""

    role: str
    text: str
    turn_index: int = 0


@dataclass(frozen=True)
class OffsetSpan:
    """Bidirectional character and UTF-8 byte offset span in raw query text."""

    norm_start: int
    norm_end: int
    raw_char_start: int
    raw_char_end: int
    raw_byte_start: int
    raw_byte_end: int


@dataclass(frozen=True)
class LexedToken:
    """Normalized token linked to its exact original substring and UTF-8 byte range."""

    surface: str
    raw_slice: str
    raw_bytes_hex: str
    span: OffsetSpan
    token_kind: str
    canonical_term: str = ""

    def to_dict(self) -> dict[str, object]:
        return {
            "surface": self.surface,
            "raw_slice": self.raw_slice,
            "raw_bytes_hex": self.raw_bytes_hex,
            "token_kind": self.token_kind,
            "canonical_term": self.canonical_term,
            "norm_start": self.span.norm_start,
            "norm_end": self.span.norm_end,
            "raw_char_start": self.span.raw_char_start,
            "raw_char_end": self.span.raw_char_end,
            "raw_byte_start": self.span.raw_byte_start,
            "raw_byte_end": self.span.raw_byte_end,
        }


@dataclass(frozen=True)
class LexedQuery:
    """Output of multi-turn cableway query normalization and offset-preserving lexing."""

    raw_query: str
    normalized_query: str
    resolved_query: str
    stripped_zero_width_count: int
    char_map: tuple[tuple[int, int, int, int], ...]
    tokens: tuple[LexedToken, ...]
    domain_terms: tuple[str, ...]
    part_codes: tuple[str, ...]
    metric_specs: tuple[str, ...]
    context_anchors: tuple[str, ...]
    bigrams: tuple[str, ...] = field(default_factory=tuple)

    def slice_raw_by_norm(self, norm_start: int, norm_end: int) -> tuple[str, int, int]:
        """Recover exact raw substring and UTF-8 byte offsets for a normalized range."""
        if norm_start < 0 or norm_end < norm_start or norm_end > len(self.char_map):
            raise ValueError(f"Normalized slice [{norm_start}, {norm_end}) out of bounds")
        if norm_start == norm_end:
            if norm_start < len(self.char_map):
                c0, _, b0, _ = self.char_map[norm_start]
                return "", b0, b0
            total_bytes = len(self.raw_query.encode("utf-8"))
            return "", total_bytes, total_bytes
        raw_c_start = self.char_map[norm_start][0]
        raw_c_end = self.char_map[norm_end - 1][1]
        raw_b_start = self.char_map[norm_start][2]
        raw_b_end = self.char_map[norm_end - 1][3]
        return self.raw_query[raw_c_start:raw_c_end], raw_b_start, raw_b_end
