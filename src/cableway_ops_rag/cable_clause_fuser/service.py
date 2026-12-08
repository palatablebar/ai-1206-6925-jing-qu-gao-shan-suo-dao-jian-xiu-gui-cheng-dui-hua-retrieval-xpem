"""Service for BM25 lexical scoring, operating-condition cosine matching, and RRF fusion."""

from __future__ import annotations

import math
import re
from collections import Counter
from typing import Any, Mapping, Sequence

from .contracts import ClauseCandidateScore, ConditionProfile, FusionResponse

WORD_TOKEN_RE = re.compile(r"[a-z0-9]+(?:[.\-][a-z0-9]+)*")


def tokenize_for_bm25(text: str, extra_terms: Sequence[str] = ()) -> list[str]:
    """Produce bigram CJK and alphanumeric tokens for Okapi BM25."""
    lowered = text.lower()
    tokens: list[str] = WORD_TOKEN_RE.findall(lowered)
    compact_cjk = "".join(ch for ch in lowered if "\u4e00" <= ch <= "\u9fff")
    if len(compact_cjk) == 1:
        tokens.append(compact_cjk)
    else:
        for idx in range(max(0, len(compact_cjk) - 1)):
            tokens.append(compact_cjk[idx : idx + 2])
    for term in extra_terms:
        norm_term = term.strip().lower()
        if norm_term:
            tokens.append(norm_term)
            tokens.append(norm_term)
    return tokens


def cosine_similarity(vec_a: Sequence[float], vec_b: Sequence[float]) -> float:
    """Compute bounded [-1, 1] cosine similarity with zero-norm protection."""
    dot = sum(a * b for a, b in zip(vec_a, vec_b))
    norm_a = math.sqrt(sum(a * a for a in vec_a))
    norm_b = math.sqrt(sum(b * b for b in vec_b))
    if norm_a <= 1e-12 or norm_b <= 1e-12:
        return 0.0
    return max(-1.0, min(1.0, dot / (norm_a * norm_b)))


def naive_linear_sum_scores(
    bm25_scores: Mapping[str, float],
    cond_scores: Mapping[str, float],
) -> list[tuple[str, float]]:
    """Baseline uncalibrated linear addition sensitive to arbitrary channel scaling."""
    combined = [
        (cid, bm25_scores.get(cid, 0.0) + cond_scores.get(cid, 0.0))
        for cid in sorted(set(bm25_scores) | set(cond_scores))
    ]
    combined.sort(key=lambda item: (-item[1], item[0]))
    return combined


class CableClauseFuser:
    """Performs scale-invariant Reciprocal Rank Fusion over BM25 and condition channels."""

    def __init__(
        self,
        bm25_k1: float = 1.5,
        bm25_b: float = 0.75,
        rrf_k: int = 60,
        bm25_weight: float = 1.0,
        condition_weight: float = 1.0,
        ips_gamma: float = 0.35,
    ) -> None:
        self.bm25_k1 = bm25_k1
        self.bm25_b = bm25_b
        self.rrf_k = max(1, int(rrf_k))
        self.bm25_weight = bm25_weight
        self.condition_weight = condition_weight
        self.ips_gamma = ips_gamma

    def _compute_bm25(
        self,
        query_tokens: Sequence[str],
        docs_tokens: Mapping[str, list[str]],
    ) -> dict[str, tuple[float, tuple[str, ...]]]:
        num_docs = len(docs_tokens)
        if num_docs == 0:
            return {}
        avgdl = sum(len(toks) for toks in docs_tokens.values()) / max(1, num_docs)
        avgdl = max(avgdl, 1.0)

        df: Counter[str] = Counter()
        tf_by_doc: dict[str, Counter[str]] = {}
        for cid, toks in docs_tokens.items():
            counts = Counter(toks)
            tf_by_doc[cid] = counts
            for term in counts:
                df[term] += 1

        q_unique = list(dict.fromkeys(query_tokens))
        scores: dict[str, tuple[float, tuple[str, ...]]] = {}
        for cid, counts in tf_by_doc.items():
            dl = max(1, sum(counts.values()))
            total = 0.0
            matched: list[str] = []
            for q_term in q_unique:
                tf = counts.get(q_term, 0)
                if tf == 0:
                    continue
                matched.append(q_term)
                doc_freq = df.get(q_term, 0)
                idf = math.log(1.0 + (num_docs - doc_freq + 0.5) / (doc_freq + 0.5))
                denom = tf + self.bm25_k1 * (1.0 - self.bm25_b + self.bm25_b * (dl / avgdl))
                total += idf * (tf * (self.bm25_k1 + 1.0)) / max(denom, 1e-12)
            scores[cid] = (total, tuple(matched))
        return scores

    def fuse(
        self,
        eligible_clauses: Sequence[Mapping[str, Any]],
        query_text: str,
        query_domain_terms: Sequence[str] = (),
        query_part_codes: Sequence[str] = (),
        query_condition: ConditionProfile | Mapping[str, Any] | None = None,
        top_k: int = 5,
        exposure_positions: Mapping[str, int] | None = None,
        bm25_scale: float = 1.0,
        condition_scale: float = 1.0,
    ) -> FusionResponse:
        """Rank eligible active clauses using scale-invariant RRF + IPS debiasing."""
        if not eligible_clauses:
            return FusionResponse(
                status_code="EMPTY_ELIGIBLE_POOL",
                top_k=top_k,
                eligible_count=0,
                candidates=(),
                bm25_scale_factor=bm25_scale,
                condition_scale_factor=condition_scale,
            )

        if bm25_scale <= 0 or condition_scale <= 0:
            raise ValueError("Channel scale factors must be strictly positive")

        q_cond = (
            query_condition
            if isinstance(query_condition, ConditionProfile)
            else ConditionProfile.from_mapping(dict(query_condition) if query_condition else None)
        )
        q_vec = q_cond.as_scaled_vector()

        extra_q = list(query_domain_terms) + list(query_part_codes)
        q_tokens = tokenize_for_bm25(query_text, extra_terms=extra_q)

        docs_tokens: dict[str, list[str]] = {}
        clause_by_id: dict[str, Mapping[str, Any]] = {}
        for clause in eligible_clauses:
            cid = str(clause["clause_id"])
            clause_by_id[cid] = clause
            title = str(clause.get("title", ""))
            body = str(clause.get("body", ""))
            subsystem = str(clause.get("subsystem", ""))
            # Title and clause code receive double weighting in document token stream
            full_doc = f"{cid} {title} {title} {subsystem} {body}"
            docs_tokens[cid] = tokenize_for_bm25(full_doc)

        bm25_raw_map = self._compute_bm25(q_tokens, docs_tokens)

        bm25_scaled: dict[str, float] = {}
        cond_scaled: dict[str, float] = {}
        ips_map: dict[str, float] = {}

        for cid, clause in clause_by_id.items():
            raw_bm25, _ = bm25_raw_map.get(cid, (0.0, ()))
            pos = (exposure_positions or {}).get(cid, 1)
            propensity = 1.0 / (max(1, int(pos)) ** self.ips_gamma)
            ips_weight = min(2.5, 1.0 / max(propensity, 0.25))
            ips_map[cid] = ips_weight

            bm25_scaled[cid] = raw_bm25 * bm25_scale
            c_prof = ConditionProfile.from_mapping(clause.get("condition_profile"))
            cos = cosine_similarity(q_vec, c_prof.as_scaled_vector())
            cond_scaled[cid] = cos * condition_scale

        # Rank each channel independently with deterministic tie-breaker (-score, clause_id)
        bm25_ordered = sorted(clause_by_id.keys(), key=lambda c: (-bm25_scaled[c], c))
        cond_ordered = sorted(clause_by_id.keys(), key=lambda c: (-cond_scaled[c], c))
        bm25_ranks = {cid: idx + 1 for idx, cid in enumerate(bm25_ordered)}
        cond_ranks = {cid: idx + 1 for idx, cid in enumerate(cond_ordered)}

        fused_rows: list[ClauseCandidateScore] = []
        for cid in sorted(clause_by_id.keys()):
            r_bm25 = bm25_ranks[cid]
            r_cond = cond_ranks[cid]
            rrf_val = (
                self.bm25_weight / (self.rrf_k + r_bm25)
                + self.condition_weight / (self.rrf_k + r_cond)
            )
            # Mild IPS tie-adjustment strictly bounded inside rank band
            adjusted_rrf = rrf_val * (1.0 + 0.02 * (ips_map[cid] - 1.0))
            clause = clause_by_id[cid]
            _, matched_terms = bm25_raw_map.get(cid, (0.0, ()))
            fused_rows.append(
                ClauseCandidateScore(
                    clause_id=cid,
                    title=str(clause.get("title", "")),
                    subsystem=str(clause.get("subsystem", "")),
                    bm25_raw=bm25_scaled[cid],
                    bm25_rank=r_bm25,
                    condition_cosine=cond_scaled[cid] / condition_scale,
                    condition_rank=r_cond,
                    ips_weight=ips_map[cid],
                    rrf_score=adjusted_rrf,
                    final_rank=0,
                    matched_terms=matched_terms,
                )
            )

        fused_rows.sort(key=lambda item: (-item.rrf_score, item.clause_id))
        ranked: list[ClauseCandidateScore] = []
        for idx, row in enumerate(fused_rows[: max(1, top_k)], start=1):
            ranked.append(
                ClauseCandidateScore(
                    clause_id=row.clause_id,
                    title=row.title,
                    subsystem=row.subsystem,
                    bm25_raw=row.bm25_raw,
                    bm25_rank=row.bm25_rank,
                    condition_cosine=row.condition_cosine,
                    condition_rank=row.condition_rank,
                    ips_weight=row.ips_weight,
                    rrf_score=row.rrf_score,
                    final_rank=idx,
                    matched_terms=row.matched_terms,
                )
            )

        has_any_lexical_hit = any(r.bm25_raw > 0.0 for r in ranked)
        status = "FUSION_OK" if has_any_lexical_hit else "ZERO_LEXICAL_MATCH"
        return FusionResponse(
            status_code=status,
            top_k=top_k,
            eligible_count=len(eligible_clauses),
            candidates=tuple(ranked),
            bm25_scale_factor=bm25_scale,
            condition_scale_factor=condition_scale,
        )
