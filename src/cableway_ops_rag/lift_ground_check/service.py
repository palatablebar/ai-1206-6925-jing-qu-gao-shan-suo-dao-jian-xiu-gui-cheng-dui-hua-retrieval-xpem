"""Service for temperature-scaled softmax, Helmholtz free-energy OOD rejection, and grounding."""

from __future__ import annotations

import math
import re
from typing import Any, Mapping, Sequence

from .contracts import GroundedChecklistItem, GroundingReport, OodAssessment

INTENT_KEYWORDS: dict[str, tuple[str, ...]] = {
    "GRIP_INSPECTION": ("抱索器", "碟形弹簧", "碟簧", "钳口", "防滑块", "滚轮", "抱索力", "扭矩", "t826"),
    "WIRE_ROPE_NDT": ("钢丝绳", "运载索", "牵引索", "承载索", "断丝", "捻距", "编接头", "绳径"),
    "HYDRAULIC_BRAKE": ("制动器", "高速制动", "液压站", "蓄能器", "安全回路", "闸瓦", "减速度"),
    "TOWER_SHEAVE": ("托索轮", "衬垫", "偏磨", "脱索开关", "rpd", "支架"),
    "RESCUE_EVAC": ("紧急制动", "风速", "覆冰", "清线", "辅驱", "安全总监", "停运"),
}

OOD_HINTS = ("门票", "票价", "餐厅", "美食", "酒店", "攻略", "旅游", "景区打卡", "股票", "天气预报", "写诗")
CITE_TAG_RE = re.compile(r"\[([A-Za-z0-9_-]+)@([A-Za-z0-9_.-]+)\]")
SENTENCE_SPLIT_RE = re.compile(r"[。；;\n]+")
TOKEN_EXTRACT_RE = re.compile(r"[a-z0-9]+(?:[.\-][a-z0-9]+)*|[\u4e00-\u9fff]{2,}")


def temperature_scaled_softmax(logits: Sequence[float], temperature: float = 1.25) -> list[float]:
    """Compute numerically stable shifted softmax under temperature scaling."""
    if not logits:
        return []
    temp = max(1e-6, float(temperature))
    scaled = [float(z) / temp for z in logits]
    max_s = max(scaled)
    exps = [math.exp(v - max_s) for v in scaled]
    denom = sum(exps)
    if denom <= 0.0:
        return [1.0 / len(logits)] * len(logits)
    return [val / denom for val in exps]


def helmholtz_free_energy(logits: Sequence[float], temperature: float = 1.25) -> float:
    """Compute Helmholtz free energy E(x; T) = -T * log(sum_k exp(z_k / T))."""
    if not logits:
        return 0.0
    temp = max(1e-6, float(temperature))
    scaled = [float(z) / temp for z in logits]
    max_s = max(scaled)
    sum_exp = sum(math.exp(v - max_s) for v in scaled)
    return -temp * (max_s + math.log(max(sum_exp, 1e-30)))


def compute_ece(
    logits_batch: Sequence[Sequence[float]],
    labels: Sequence[int],
    temperature: float = 1.0,
    num_bins: int = 10,
) -> float:
    """Compute Expected Calibration Error across confidence bins."""
    if not logits_batch or len(logits_batch) != len(labels):
        return 0.0
    bins: list[list[tuple[float, int]]] = [[] for _ in range(max(1, num_bins))]
    total = len(logits_batch)
    for logits, label in zip(logits_batch, labels):
        probs = temperature_scaled_softmax(logits, temperature=temperature)
        pred_idx = max(range(len(probs)), key=lambda i: probs[i])
        conf = probs[pred_idx]
        correct = 1 if pred_idx == label else 0
        b_idx = min(len(bins) - 1, int(conf * len(bins)))
        bins[b_idx].append((conf, correct))

    ece = 0.0
    for bucket in bins:
        if not bucket:
            continue
        avg_conf = sum(c for c, _ in bucket) / len(bucket)
        avg_acc = sum(y for _, y in bucket) / len(bucket)
        ece += (len(bucket) / total) * abs(avg_acc - avg_conf)
    return ece


def _lexical_overlap_tokens(text: str) -> set[str]:
    low = text.lower()
    tokens: set[str] = set()
    for match in TOKEN_EXTRACT_RE.findall(low):
        tokens.add(match)
        if "\u4e00" <= match[0] <= "\u9fff" and len(match) >= 2:
            for i in range(len(match) - 1):
                tokens.add(match[i : i + 2])
    return tokens


class LiftGroundChecker:
    """Verifies cableway query domain validity (OOD) and sentence-level clause provenance."""

    def __init__(
        self,
        temperature: float = 1.25,
        ood_free_energy_threshold: float = -1.65,
        min_domain_token_hits: int = 1,
        min_sentence_overlap: float = 0.15,
    ) -> None:
        self.temperature = temperature
        self.ood_free_energy_threshold = ood_free_energy_threshold
        self.min_domain_token_hits = min_domain_token_hits
        self.min_sentence_overlap = min_sentence_overlap

    def compute_intent_logits(
        self,
        resolved_query: str,
        domain_terms: Sequence[str] = (),
        part_codes: Sequence[str] = (),
        max_bm25: float = 0.0,
    ) -> tuple[list[str], list[float], int]:
        """Score query evidence against cableway maintenance intent classes."""
        low = resolved_query.lower()
        intent_names = list(INTENT_KEYWORDS.keys())
        logits: list[float] = []
        total_kw_hits = 0

        for intent in intent_names:
            kws = INTENT_KEYWORDS[intent]
            hits = sum(1 for kw in kws if kw in low)
            total_kw_hits += hits
            # Base negative prior; positive evidence raises logit strongly
            logit = -0.95 + 1.35 * hits + 0.15 * min(max_bm25, 6.0) * (1.0 if hits > 0 else 0.0)
            if intent == "GRIP_INSPECTION" and any(pc.startswith("T8") for pc in part_codes):
                logit += 1.2
            logits.append(logit)

        domain_hits = max(len(domain_terms), total_kw_hits)
        if any(hint in low for hint in OOD_HINTS) and total_kw_hits == 0:
            logits = [-1.15 for _ in intent_names]
            domain_hits = 0

        return intent_names, logits, domain_hits

    def assess_ood(
        self,
        resolved_query: str,
        domain_terms: Sequence[str] = (),
        part_codes: Sequence[str] = (),
        max_bm25: float = 0.0,
    ) -> OodAssessment:
        """Evaluate Helmholtz free energy and domain evidence to reject non-ropeway queries."""
        intent_names, logits, domain_hits = self.compute_intent_logits(
            resolved_query,
            domain_terms=domain_terms,
            part_codes=part_codes,
            max_bm25=max_bm25,
        )
        probs = temperature_scaled_softmax(logits, temperature=self.temperature)
        free_e = helmholtz_free_energy(logits, temperature=self.temperature)
        best_idx = max(range(len(probs)), key=lambda i: probs[i])
        intent_probs = {name: round(p, 6) for name, p in zip(intent_names, probs)}

        low = resolved_query.lower()
        explicit_ood_hint = any(hint in low for hint in OOD_HINTS)
        is_ood = (
            free_e > self.ood_free_energy_threshold
            or domain_hits < self.min_domain_token_hits
            or (explicit_ood_hint and total_hits_zero(low))
        )
        reason = "OOD_NON_ROPEWAY_QUERY" if is_ood else "IN_DOMAIN_VERIFIED"
        return OodAssessment(
            is_ood=is_ood,
            reason_code=reason,
            free_energy=round(free_e, 6),
            free_energy_threshold=self.ood_free_energy_threshold,
            max_calibrated_prob=round(probs[best_idx], 6),
            predicted_intent=intent_names[best_idx],
            intent_probs=intent_probs,
            domain_term_hits=domain_hits,
        )

    def synthesize_checklist_sentences(
        self,
        top_clauses: Sequence[Mapping[str, Any]],
        edition_id: str,
        max_steps: int = 3,
    ) -> list[str]:
        """Construct citation-anchored maintenance checklist sentences strictly from active clauses."""
        sentences: list[str] = []
        for clause in top_clauses[:max_steps]:
            cid = str(clause["clause_id"])
            title = str(clause.get("title", "")).strip()
            body = str(clause.get("body", "")).strip()
            first_part = next((seg.strip() for seg in SENTENCE_SPLIT_RE.split(body) if seg.strip()), title)
            sentences.append(f"核查{title}：{first_part} [{cid}@{edition_id}]")
        return sentences

    def verify_checklist_grounding(
        self,
        sentences: Sequence[str],
        authorized_active_clauses: Mapping[str, Mapping[str, Any]],
        edition_id: str,
        ood_assessment: OodAssessment,
    ) -> GroundingReport:
        """Verify every checklist sentence cites an authorized active clause with lexical grounding."""
        if ood_assessment.is_ood:
            return GroundingReport(
                decision_status="REFUSED",
                reason_code=ood_assessment.reason_code,
                grounding_ratio=0.0,
                total_sentences=0,
                verified_count=0,
                rejected_count=0,
                ood_assessment=ood_assessment,
                items=(),
                blocked_citations=(),
            )

        if not sentences:
            return GroundingReport(
                decision_status="REFUSED",
                reason_code="NO_ELIGIBLE_CLAUSES",
                grounding_ratio=0.0,
                total_sentences=0,
                verified_count=0,
                rejected_count=0,
                ood_assessment=ood_assessment,
                items=(),
                blocked_citations=(),
            )

        items: list[GroundedChecklistItem] = []
        blocked_cites: list[str] = []
        verified_count = 0

        for idx, raw_sent in enumerate(sentences, start=1):
            sent = raw_sent.strip()
            cites = CITE_TAG_RE.findall(sent)
            if not cites:
                items.append(
                    GroundedChecklistItem(
                        step_index=idx,
                        statement=sent,
                        cited_clause_id="",
                        cited_edition_id="",
                        overlap_score=0.0,
                        verified=False,
                        reason_code="MISSING_CITATION",
                    )
                )
                continue

            cid, cite_ed = cites[0]
            clause = authorized_active_clauses.get(cid)
            if clause is None:
                blocked_cites.append(cid)
                items.append(
                    GroundedChecklistItem(
                        step_index=idx,
                        statement=sent,
                        cited_clause_id=cid,
                        cited_edition_id=cite_ed,
                        overlap_score=0.0,
                        verified=False,
                        reason_code="UNAUTHORIZED_OR_INACTIVE_CLAUSE",
                    )
                )
                continue

            if cite_ed != edition_id:
                blocked_cites.append(f"{cid}@{cite_ed}")
                items.append(
                    GroundedChecklistItem(
                        step_index=idx,
                        statement=sent,
                        cited_clause_id=cid,
                        cited_edition_id=cite_ed,
                        overlap_score=0.0,
                        verified=False,
                        reason_code="STALE_EDITION_CITATION",
                    )
                )
                continue

            sent_clean = CITE_TAG_RE.sub("", sent)
            sent_tokens = _lexical_overlap_tokens(sent_clean)
            source_text = f"{clause.get('title', '')} {clause.get('body', '')}"
            src_tokens = _lexical_overlap_tokens(source_text)
            if not sent_tokens:
                overlap = 0.0
            else:
                overlap = len(sent_tokens & src_tokens) / len(sent_tokens)

            if overlap < self.min_sentence_overlap:
                items.append(
                    GroundedChecklistItem(
                        step_index=idx,
                        statement=sent,
                        cited_clause_id=cid,
                        cited_edition_id=cite_ed,
                        overlap_score=round(overlap, 4),
                        verified=False,
                        reason_code="LOW_PROVENANCE_OVERLAP",
                    )
                )
                continue

            verified_count += 1
            items.append(
                GroundedChecklistItem(
                    step_index=idx,
                    statement=sent,
                    cited_clause_id=cid,
                    cited_edition_id=cite_ed,
                    overlap_score=round(overlap, 4),
                    verified=True,
                    reason_code="GROUNDED_OK",
                )
            )

        total = len(sentences)
        ratio = verified_count / total if total > 0 else 0.0
        rejected = total - verified_count
        if rejected > 0:
            status = "GROUNDING_REJECTED"
            reason = "UNGROUNDED_OR_UNAUTHORIZED_SENTENCE"
        else:
            status = "ISSUED"
            reason = "CHECKLIST_VERIFIED"

        return GroundingReport(
            decision_status=status,
            reason_code=reason,
            grounding_ratio=round(ratio, 4),
            total_sentences=total,
            verified_count=verified_count,
            rejected_count=rejected,
            ood_assessment=ood_assessment,
            items=tuple(items),
            blocked_citations=tuple(dict.fromkeys(blocked_cites)),
        )


def total_hits_zero(low_query: str) -> bool:
    for kws in INTENT_KEYWORDS.values():
        if any(kw in low_query for kw in kws):
            return False
    return True
