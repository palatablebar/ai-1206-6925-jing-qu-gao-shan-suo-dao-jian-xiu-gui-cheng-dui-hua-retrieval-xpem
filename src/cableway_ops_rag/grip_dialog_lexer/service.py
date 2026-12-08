"""Service for multi-turn cableway query cleaning, coreference expansion, and offset restoration."""

from __future__ import annotations

import re
import unicodedata
from typing import Iterable, Sequence

from .contracts import DialogTurn, LexedQuery, LexedToken, OffsetSpan

ZERO_WIDTH_CODEPOINTS = frozenset({
    "\u200b",
    "\u200c",
    "\u200d",
    "\u200e",
    "\u200f",
    "\u2060",
    "\ufeff",
    "\ufe0f",
    "\ufe0e",
})

DOMAIN_TERM_SYNONYMS: dict[str, str] = {
    "抱索器": "抱索器",
    "脱挂抱索器": "抱索器",
    "钳口": "钳口",
    "活动钳口": "钳口",
    "防滑块": "防滑块",
    "碟簧": "碟形弹簧",
    "碟形弹簧": "碟形弹簧",
    "滚轮": "滚轮",
    "导向滚轮": "滚轮",
    "钢丝绳": "钢丝绳",
    "运载索": "钢丝绳",
    "牵引索": "钢丝绳",
    "承载索": "钢丝绳",
    "主绳": "钢丝绳",
    "断丝": "断丝",
    "捻距": "捻距",
    "编接头": "编接头",
    "托索轮": "托索轮",
    "衬垫": "衬垫",
    "聚氨酯衬垫": "衬垫",
    "脱索开关": "RPD",
    "rpd": "RPD",
    "液压站": "液压站",
    "制动器": "制动器",
    "高速制动器": "制动器",
    "紧急制动": "紧急制动",
    "蓄能器": "蓄能器",
    "安全回路": "安全回路",
    "风速联锁": "风速联锁",
    "迂回轮": "迂回轮",
    "张紧": "张紧",
    "抱索力": "抱索力",
    "扭矩": "扭矩",
    "辅驱": "辅驱",
    "覆冰": "覆冰",
    "清线": "清线",
}

PRONOUN_MARKERS = ("它", "它们", "该部件", "这个部件", "上述", "那组", "这条")
PART_CODE_RE = re.compile(r"^[A-Za-z]{1,4}[-]?\d{2,4}[A-Za-z]?$")
METRIC_SPEC_RE = re.compile(
    r"^\d+(?:\.\d+)?(?:mm|cm|kn|mpa|n·m|nm|m/s|m/s\^2|℃|%|hz)$",
    re.IGNORECASE,
)
TOKEN_PATTERN = re.compile(
    r"[A-Za-z0-9]+(?:[.\-·/^][A-Za-z0-9]+)*℃?%?|[\u4e00-\u9fff]+",
    re.UNICODE,
)


def _is_combining_mark(ch: str) -> bool:
    return unicodedata.category(ch).startswith("M")


def _compute_utf8_byte_offsets(raw: str) -> list[int]:
    offsets = [0]
    acc = 0
    for ch in raw:
        acc += len(ch.encode("utf-8"))
        offsets.append(acc)
    return offsets


def _normalize_char_unit(ch: str) -> str:
    if ch in ZERO_WIDTH_CODEPOINTS:
        return ""
    if _is_combining_mark(ch):
        return ""
    if ch == "\u3000":
        return " "
    norm = unicodedata.normalize("NFKC", ch)
    if norm == "·":
        return "·"
    return norm


def normalize_with_alignment(raw_text: str) -> tuple[str, tuple[tuple[int, int, int, int], ...], int]:
    """Normalize full-width/zero-width/combining text while tracking raw char and UTF-8 byte spans."""
    byte_offsets = _compute_utf8_byte_offsets(raw_text)
    norm_chars: list[str] = []
    char_map: list[tuple[int, int, int, int]] = []
    stripped_zero_width = 0

    idx = 0
    total_len = len(raw_text)
    while idx < total_len:
        ch = raw_text[idx]
        if ch in ZERO_WIDTH_CODEPOINTS:
            stripped_zero_width += 1
            idx += 1
            continue

        cluster_end = idx + 1
        while cluster_end < total_len and _is_combining_mark(raw_text[cluster_end]):
            cluster_end += 1

        base_norm = _normalize_char_unit(ch)
        if not base_norm:
            stripped_zero_width += 1
            idx = cluster_end
            continue

        raw_b0 = byte_offsets[idx]
        raw_b1 = byte_offsets[cluster_end]
        for out_ch in base_norm:
            norm_chars.append(out_ch)
            char_map.append((idx, cluster_end, raw_b0, raw_b1))
        idx = cluster_end

    return "".join(norm_chars), tuple(char_map), stripped_zero_width


class GripDialogLexer:
    """Cleans multi-turn cableway maintenance utterances with exact offset preservation."""

    def __init__(self, extra_synonyms: dict[str, str] | None = None) -> None:
        self.synonyms = dict(DOMAIN_TERM_SYNONYMS)
        if extra_synonyms:
            for key, val in extra_synonyms.items():
                self.synonyms[key.lower()] = val
        self._sorted_keys = sorted(self.synonyms.keys(), key=len, reverse=True)

    def _extract_domain_terms(self, normalized_text: str) -> list[str]:
        lowered = normalized_text.lower()
        found: list[str] = []
        seen: set[str] = set()
        for key in self._sorted_keys:
            if key in lowered:
                canonical = self.synonyms[key]
                if canonical not in seen:
                    seen.add(canonical)
                    found.append(canonical)
        return found

    def _classify_token(self, surface: str) -> tuple[str, str]:
        low = surface.lower()
        if low in self.synonyms:
            return "DOMAIN_TERM", self.synonyms[low]
        if PART_CODE_RE.match(surface):
            return "PART_CODE", surface.upper()
        if METRIC_SPEC_RE.match(surface):
            return "METRIC_SPEC", low
        for key in self._sorted_keys:
            if len(key) >= 2 and key in low:
                return "DOMAIN_TERM", self.synonyms[key]
        if len(surface) == 1 and not ("\u4e00" <= surface <= "\u9fff"):
            return "SYMBOL", low
        return "GENERAL", low

    def _expand_cjk_subterms(self, token_text: str) -> list[str]:
        hits: list[str] = []
        low = token_text.lower()
        for key in self._sorted_keys:
            if key in low:
                canon = self.synonyms[key]
                if canon not in hits:
                    hits.append(canon)
        return hits

    @staticmethod
    def _build_char_bigrams(text: str) -> tuple[str, ...]:
        compact = re.sub(r"\s+", "", text.lower())
        if not compact:
            return ()
        if len(compact) == 1:
            return (compact,)
        seen: list[str] = []
        added: set[str] = set()
        for i in range(len(compact) - 1):
            bg = compact[i : i + 2]
            if bg not in added:
                added.add(bg)
                seen.append(bg)
        return tuple(seen)

    def lex_query(
        self,
        raw_query: str,
        turns: Sequence[DialogTurn | dict[str, str]] | None = None,
    ) -> LexedQuery:
        """Normalize raw query, keep exact char/UTF-8 offsets, and resolve multi-turn references."""
        norm_text, char_map, stripped_zw = normalize_with_alignment(raw_query)
        raw_bytes = raw_query.encode("utf-8")

        tokens: list[LexedToken] = []
        domain_terms: list[str] = []
        part_codes: list[str] = []
        metric_specs: list[str] = []
        seen_domain: set[str] = set()

        for match in TOKEN_PATTERN.finditer(norm_text):
            n_start, n_end = match.span()
            surface = match.group(0)
            raw_c0 = char_map[n_start][0]
            raw_c1 = char_map[n_end - 1][1]
            raw_b0 = char_map[n_start][2]
            raw_b1 = char_map[n_end - 1][3]
            raw_slice = raw_query[raw_c0:raw_c1]
            raw_hex = raw_bytes[raw_b0:raw_b1].hex()

            kind, canonical = self._classify_token(surface)
            span = OffsetSpan(
                norm_start=n_start,
                norm_end=n_end,
                raw_char_start=raw_c0,
                raw_char_end=raw_c1,
                raw_byte_start=raw_b0,
                raw_byte_end=raw_b1,
            )
            tokens.append(
                LexedToken(
                    surface=surface,
                    raw_slice=raw_slice,
                    raw_bytes_hex=raw_hex,
                    span=span,
                    token_kind=kind,
                    canonical_term=canonical,
                )
            )
            if kind == "PART_CODE" and canonical not in part_codes:
                part_codes.append(canonical)
            elif kind == "METRIC_SPEC" and canonical not in metric_specs:
                metric_specs.append(canonical)
            if "\u4e00" <= surface[0] <= "\u9fff":
                for sub_term in self._expand_cjk_subterms(surface):
                    if sub_term not in seen_domain:
                        seen_domain.add(sub_term)
                        domain_terms.append(sub_term)
            elif kind == "DOMAIN_TERM" and canonical not in seen_domain:
                seen_domain.add(canonical)
                domain_terms.append(canonical)

        context_anchors: list[str] = []
        if turns:
            for item in turns:
                turn_text = item.text if isinstance(item, DialogTurn) else str(item.get("text", ""))
                turn_norm, _, _ = normalize_with_alignment(turn_text)
                for term in self._extract_domain_terms(turn_norm):
                    if term not in context_anchors:
                        context_anchors.append(term)
                for match in TOKEN_PATTERN.finditer(turn_norm):
                    surf = match.group(0)
                    if PART_CODE_RE.match(surf):
                        code = surf.upper()
                        if code not in context_anchors:
                            context_anchors.append(code)

        needs_coref = any(p in norm_text for p in PRONOUN_MARKERS) or len(domain_terms) == 0
        resolved_parts = [norm_text]
        if context_anchors and needs_coref:
            missing = [a for a in context_anchors if a not in domain_terms and a not in part_codes]
            if missing:
                resolved_parts.append(" ".join(missing))
            for anchor in context_anchors:
                if anchor in self.synonyms.values() and anchor not in seen_domain:
                    seen_domain.add(anchor)
                    domain_terms.append(anchor)
                elif PART_CODE_RE.match(anchor) and anchor not in part_codes:
                    part_codes.append(anchor)

        resolved_query = " ".join(part for part in resolved_parts if part).strip()
        bigrams = self._build_char_bigrams(resolved_query)

        return LexedQuery(
            raw_query=raw_query,
            normalized_query=norm_text,
            resolved_query=resolved_query,
            stripped_zero_width_count=stripped_zw,
            char_map=char_map,
            tokens=tuple(tokens),
            domain_terms=tuple(domain_terms),
            part_codes=tuple(part_codes),
            metric_specs=tuple(metric_specs),
            context_anchors=tuple(context_anchors),
            bigrams=bigrams,
        )

    def extract_text_terms(self, text: str) -> tuple[tuple[str, ...], tuple[str, ...], tuple[str, ...]]:
        """Tokenize SOP clause text into canonical domain terms, part codes, and character bigrams."""
        norm, _, _ = normalize_with_alignment(text)
        terms = tuple(self._extract_domain_terms(norm))
        parts: list[str] = []
        for match in TOKEN_PATTERN.finditer(norm):
            surf = match.group(0)
            if PART_CODE_RE.match(surf) and surf.upper() not in parts:
                parts.append(surf.upper())
        return terms, tuple(parts), self._build_char_bigrams(norm)
