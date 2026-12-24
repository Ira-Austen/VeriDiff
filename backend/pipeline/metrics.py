"""Union-interval similarity/diff metrics and strict §1.2 outcome/coverage judgment (§1.2, §3.6, A06)."""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
from typing import Any

Interval = tuple[int, int]  # half-open [start, end)


def merge_intervals(intervals: Iterable[Interval]) -> list[Interval]:
    """Return sorted disjoint union of valid half-open intervals [s, e) with e > s."""
    valid = sorted((s, e) for s, e in intervals if e > s)
    if not valid:
        return []
    merged: list[Interval] = [valid[0]]
    for s, e in valid[1:]:
        prev_s, prev_e = merged[-1]
        if s <= prev_e:
            merged[-1] = (prev_s, max(prev_e, e))
        else:
            merged.append((s, e))
    return merged


def interval_length(intervals: Iterable[Interval]) -> int:
    return sum(e - s for s, e in merge_intervals(intervals))


def intersect_intervals(a: Iterable[Interval], b: Iterable[Interval]) -> list[Interval]:
    """Compute exact intersection of two interval sets."""
    ma = merge_intervals(a)
    mb = merge_intervals(b)
    out: list[Interval] = []
    i = j = 0
    while i < len(ma) and j < len(mb):
        s = max(ma[i][0], mb[j][0])
        e = min(ma[i][1], mb[j][1])
        if e > s:
            out.append((s, e))
        if ma[i][1] < mb[j][1]:
            i += 1
        else:
            j += 1
    return out


def subtract_intervals(base: Iterable[Interval], excluded: Iterable[Interval]) -> list[Interval]:
    """Subtract excluded intervals (e.g. templates/ignored ranges) from base intervals (§3.4 & §3.6)."""
    mb = merge_intervals(base)
    me = merge_intervals(excluded)
    if not me:
        return mb
    out: list[Interval] = []
    j = 0
    for bs, be in mb:
        cur = bs
        while j < len(me) and me[j][1] <= cur:
            j += 1
        k = j
        while k < len(me) and me[k][0] < be:
            es, ee = me[k]
            if es > cur:
                out.append((cur, es))
            cur = max(cur, ee)
            if cur >= be:
                break
            k += 1
        if cur < be:
            out.append((cur, be))
    return out


@dataclass(frozen=True)
class SimilarityMetrics:
    effective_len_a: int
    effective_len_b: int
    matched_len_a: int
    matched_len_b: int
    coverage_a: float | None
    coverage_b: float | None
    short_text_containment: float | None
    shingle_jaccard: float | None
    longest_contiguous_match: int
    hit_units_a: int
    selected_evaluable_units_a: int
    hit_units_b: int
    selected_evaluable_units_b: int
    null_reasons: dict[str, str]

    def to_dict(self) -> dict[str, Any]:
        return {
            "effective_len_a": self.effective_len_a,
            "effective_len_b": self.effective_len_b,
            "matched_len_a": self.matched_len_a,
            "matched_len_b": self.matched_len_b,
            "coverage_a": self.coverage_a,
            "coverage_b": self.coverage_b,
            "short_text_containment": self.short_text_containment,
            "shingle_jaccard": self.shingle_jaccard,
            "longest_contiguous_match": self.longest_contiguous_match,
            "hit_unit_ratio_a": (
                self.hit_units_a / self.selected_evaluable_units_a
                if self.selected_evaluable_units_a > 0
                else None
            ),
            "hit_unit_ratio_b": (
                self.hit_units_b / self.selected_evaluable_units_b
                if self.selected_evaluable_units_b > 0
                else None
            ),
            "null_reasons": self.null_reasons,
        }


def compute_similarity_metrics(
    *,
    effective_ranges_a: Iterable[Interval],
    effective_ranges_b: Iterable[Interval],
    matched_intervals_a: Iterable[Interval],
    matched_intervals_b: Iterable[Interval],
    shingles_a: set[str] | None = None,
    shingles_b: set[str] | None = None,
    hit_units_a: int = 0,
    selected_evaluable_units_a: int = 0,
    hit_units_b: int = 0,
    selected_evaluable_units_b: int = 0,
    longest_contiguous_override: int | None = None,
) -> SimilarityMetrics:
    """Compute exact §3.6 metrics guaranteeing union-bounded [0, 1] ratios and explicit null reasons."""
    eff_a = merge_intervals(effective_ranges_a)
    eff_b = merge_intervals(effective_ranges_b)
    len_a = interval_length(eff_a)
    len_b = interval_length(eff_b)

    # Intersect verified matches with effective ranges and take union -> guaranteed <= len_a, len_b
    hit_a = intersect_intervals(matched_intervals_a, eff_a)
    hit_b = intersect_intervals(matched_intervals_b, eff_b)
    m_a = interval_length(hit_a)
    m_b = interval_length(hit_b)

    null_reasons: dict[str, str] = {}
    if len_a > 0:
        cov_a: float | None = m_a / len_a
    else:
        cov_a = None
        null_reasons["coverage_a"] = "EMPTY_EFFECTIVE_DENOMINATOR_A"

    if len_b > 0:
        cov_b: float | None = m_b / len_b
    else:
        cov_b = None
        null_reasons["coverage_b"] = "EMPTY_EFFECTIVE_DENOMINATOR_B"

    if cov_a is None or cov_b is None:
        containment: float | None = None
        null_reasons["short_text_containment"] = "ZERO_EFFECTIVE_DENOMINATOR"
    elif len_a < len_b:
        containment = cov_a
    elif len_b < len_a:
        containment = cov_b
    else:
        containment = min(cov_a, cov_b)

    jaccard: float | None
    if shingles_a is None or shingles_b is None:
        jaccard = None
        null_reasons["shingle_jaccard"] = "SHINGLE_CHANNEL_NOT_APPLICABLE"
    elif len(shingles_a) == 0 and len(shingles_b) == 0:
        jaccard = None
        null_reasons["shingle_jaccard"] = "BOTH_SHINGLE_SETS_EMPTY"
    else:
        union_size = len(shingles_a | shingles_b)
        jaccard = len(shingles_a & shingles_b) / union_size if union_size > 0 else None

    if longest_contiguous_override is not None:
        longest = longest_contiguous_override
    else:
        longest = max((e - s for s, e in hit_a), default=0)

    return SimilarityMetrics(
        effective_len_a=len_a,
        effective_len_b=len_b,
        matched_len_a=m_a,
        matched_len_b=m_b,
        coverage_a=cov_a,
        coverage_b=cov_b,
        short_text_containment=containment,
        shingle_jaccard=jaccard,
        longest_contiguous_match=longest,
        hit_units_a=hit_units_a,
        selected_evaluable_units_a=selected_evaluable_units_a,
        hit_units_b=hit_units_b,
        selected_evaluable_units_b=selected_evaluable_units_b,
        null_reasons=null_reasons,
    )


def determine_outcome_and_coverage(
    *,
    mode: str,  # "diff" | "similarity"
    availability: str,  # "PRELIMINARY" | "FINAL"
    selected_units: int,
    fully_checked_units: int,
    has_verified_findings: bool,
    gaps: list[dict[str, Any]],
    has_unresolved_ambiguity: bool = False,
    has_conclusion_affecting_truncation: bool = False,
) -> tuple[str, str]:
    """Enforce §1.2 strict judgment order: never emit NO_CHANGE_FOUND/NO_MATCH_FOUND with gaps or truncation."""
    if selected_units == 0 or (fully_checked_units == 0 and not has_verified_findings):
        coverage = "NONE"
    elif (
        fully_checked_units >= selected_units
        and len(gaps) == 0
        and not has_unresolved_ambiguity
        and not has_conclusion_affecting_truncation
    ):
        coverage = "COMPLETE"
    else:
        coverage = "PARTIAL"

    if has_verified_findings:
        outcome = "CHANGES_FOUND" if mode == "diff" else "MATCHES_FOUND"
        return coverage, outcome

    # Negative conclusion strictly requires FINAL + COMPLETE + zero gaps/ambiguity/truncation (§1.2)
    if (
        availability == "FINAL"
        and coverage == "COMPLETE"
        and not gaps
        and not has_unresolved_ambiguity
        and not has_conclusion_affecting_truncation
    ):
        outcome = "NO_CHANGE_FOUND" if mode == "diff" else "NO_MATCH_FOUND"
    else:
        outcome = "INCONCLUSIVE"
    return coverage, outcome


def count_unique_diff_events(evidence_items: list[dict[str, Any]]) -> dict[str, int]:
    """Count adds, deletes, mods, and moves by unique event_id so multi-tagged edits aren't double-counted (§3.6)."""
    seen_by_kind: dict[str, set[str]] = {
        "DIFF_ADD": set(),
        "DIFF_DEL": set(),
        "DIFF_MOD": set(),
        "DIFF_MOVE": set(),
    }
    for ev in evidence_items:
        etype = ev.get("evidence_type") or ev.get("type")
        eid = ev.get("event_id")
        if etype in seen_by_kind and eid:
            seen_by_kind[etype].add(str(eid))
    return {k: len(v) for k, v in seen_by_kind.items()}
