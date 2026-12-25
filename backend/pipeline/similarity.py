"""Winnowing similarity recall, DF downweighting, template deduction, and original-text verification (§3.4)."""

from __future__ import annotations

import hashlib
import math
import re
import unicodedata
from bisect import bisect_right
from dataclasses import dataclass, field
from operator import itemgetter
from typing import Any

from backend.pipeline.geometry import Utf16Index, layout_text_with_offsets
from backend.pipeline.metrics import (
    Interval,
    SimilarityMetrics,
    compute_similarity_metrics,
    intersect_intervals,
    merge_intervals,
    subtract_intervals,
)

_CJK_CHAR_RE = re.compile(r"[\u4e00-\u9fff\u3400-\u4dbf\uf900-\ufaff]")
_WORD_RE = re.compile(r"[a-z0-9]+")


@dataclass
class RecallView:
    """Normalized recall string with exact index mapping back to original Unicode codepoint spans (§3.4)."""

    original_text: str
    recall_chars: str
    # recall_to_orig[i] = (orig_start, orig_end) for recall_chars[i]
    recall_to_orig: list[tuple[int, int]]


@dataclass(frozen=True)
class ShingleOccurrence:
    fp: int
    orig_start: int
    orig_end: int
    shingle_text: str


@dataclass
class SimilarityMatchSpan:
    match_id: str
    a_start: int
    a_end: int
    b_start: int
    b_end: int
    text_a: str
    text_b: str
    match_type: str  # "MATCH_EXACT" | "MATCH_FUZZY"
    utf16_a: tuple[int, int]
    utf16_b: tuple[int, int]


@dataclass
class SimilarityDocInput:
    doc_id: str
    text: str
    role: str = "target"  # "target" | "reference" | "exclude"
    unit_spans: list[tuple[int, int, int]] = field(default_factory=list)  # (unit_index, start, end)
    utf16: Utf16Index | None = None
    barriers: list[Interval] = field(default_factory=list)


@dataclass
class PairSimilarityResult:
    doc_a_id: str
    doc_b_id: str
    matches: list[SimilarityMatchSpan]
    metrics_after_deduction: SimilarityMetrics
    metrics_before_deduction: SimilarityMetrics
    template_excluded_a: list[Interval]
    template_excluded_b: list[Interval]
    truncated_postings: int


@dataclass
class SharedClusterGroup:
    snippet: str
    doc_ids: list[str]
    df: int
    idf_weight: float


@dataclass
class CorpusSimilarityResult:
    pairs: list[PairSimilarityResult]
    shared_groups: list[SharedClusterGroup]
    truncated_postings_total: int


def build_recall_view(original_text: str) -> RecallView:
    """Normalize width/case and drop whitespace/punctuation while retaining exact original spans."""
    chars: list[str] = []
    mapping: list[tuple[int, int]] = []
    for idx, ch in enumerate(original_text):
        norm = unicodedata.normalize("NFKC", ch).lower()
        for sub in norm:
            if sub.isspace():
                continue
            cat = unicodedata.category(sub)
            if cat.startswith(("P", "S", "C", "Z")):
                continue
            chars.append(sub)
            mapping.append((idx, idx + 1))
    return RecallView(
        original_text=original_text,
        recall_chars="".join(chars),
        recall_to_orig=mapping,
    )


def _hash64(text: str) -> int:
    digest = hashlib.blake2b(text.encode("utf-8"), digest_size=8).digest()
    return int.from_bytes(digest, "big")


def extract_shingles(
    view: RecallView,
    *,
    cjk_k: int = 6,
    latin_k: int = 3,
    excluded_orig_intervals: list[Interval] | None = None,
) -> tuple[list[ShingleOccurrence], set[str]]:
    """Extract CJK k-char shingles and Latin k-word shingles without bridging excluded intervals (§3.4)."""
    excluded = merge_intervals(excluded_orig_intervals or [])

    def _overlaps_excluded(s: int, e: int) -> bool:
        if not excluded:
            return False
        i = bisect_right(excluded, s, key=itemgetter(1))
        return i < len(excluded) and excluded[i][0] < e

    occurrences: list[ShingleOccurrence] = []
    full_set: set[str] = set()

    # 1. CJK character k-grams (skipping non-CJK gaps only when contiguous in recall view)
    rc = view.recall_chars
    n = len(rc)
    if n >= cjk_k:
        for i in range(n - cjk_k + 1):
            gram = rc[i : i + cjk_k]
            if not _CJK_CHAR_RE.search(gram):
                continue
            orig_s = view.recall_to_orig[i][0]
            orig_e = view.recall_to_orig[i + cjk_k - 1][1]
            if _overlaps_excluded(orig_s, orig_e):
                continue
            key = f"cjk:{gram}"
            full_set.add(key)
            occurrences.append(
                ShingleOccurrence(fp=_hash64(key), orig_start=orig_s, orig_end=orig_e, shingle_text=gram)
            )

    # 2. Latin word k-grams directly from original text
    words = [(m.group(0), m.start(), m.end()) for m in _WORD_RE.finditer(view.original_text.lower())]
    if len(words) >= latin_k:
        for i in range(len(words) - latin_k + 1):
            w_slice = words[i : i + latin_k]
            orig_s = w_slice[0][1]
            orig_e = w_slice[-1][2]
            if _overlaps_excluded(orig_s, orig_e):
                continue
            phrase = " ".join(w[0] for w in w_slice)
            key = f"lat:{phrase}"
            full_set.add(key)
            occurrences.append(
                ShingleOccurrence(fp=_hash64(key), orig_start=orig_s, orig_end=orig_e, shingle_text=phrase)
            )
    occurrences.sort(key=lambda o: (o.orig_start, o.orig_end))
    return occurrences, full_set


def winnow_fingerprints(
    occurrences: list[ShingleOccurrence], *, window: int = 6
) -> list[ShingleOccurrence]:
    """Schleimer-Wilkerson-Aiken Winnowing with deterministic rightmost-minimum tie breaking [4]."""
    if not occurrences:
        return []
    if len(occurrences) <= window:
        best_idx = 0
        for idx, occ in enumerate(occurrences):
            if occ.fp <= occurrences[best_idx].fp:
                best_idx = idx
        return [occurrences[best_idx]]

    selected: list[ShingleOccurrence] = []
    last_selected_idx = -1
    for win_start in range(len(occurrences) - window + 1):
        win_end = win_start + window
        min_idx = win_start
        min_fp = occurrences[win_start].fp
        for idx in range(win_start + 1, win_end):
            if occurrences[idx].fp <= min_fp:
                min_fp = occurrences[idx].fp
                min_idx = idx
        if min_idx != last_selected_idx:
            selected.append(occurrences[min_idx])
            last_selected_idx = min_idx
    return selected


_TEMPLATE_PUNCT_TABLE = str.maketrans(
    {
        "：": ":",
        "，": ",",
        "；": ";",
        "（": "(",
        "）": ")",
        "？": "?",
        "！": "!",
        "“": '"',
        "”": '"',
        "‘": "'",
        "’": "'",
        "【": "[",
        "】": "]",
    }
)
_BRIDGE_FORBIDDEN_CHARS = frozenset("0123456789０１２３４５６７８９¥￥$%‰元万亿角分.+-_＿□☐○◯")
_TEMPLATE_MAX_SEED_POSITIONS = 48
_TEMPLATE_BRIDGE_RECOVERY = 6
_TEMPLATE_BRIDGE_MIN_PREFIX = 8
_TEMPLATE_BRIDGE_MAX_EDITS = 8


def _normalize_template_text(text: str) -> tuple[str, list[int]]:
    """忽略排版空白并统一成对中英文标点宽度/引号，保留字符语义与数字边界。"""
    return layout_text_with_offsets(text.translate(_TEMPLATE_PUNCT_TABLE))


def _is_bridge_forbidden(ch: str) -> bool:
    return ch in _BRIDGE_FORBIDDEN_CHARS or ch.isdigit()


def _extend_template_match(
    text: str,
    tmpl: str,
    start_i: int,
    start_j: int,
    seed_len: int,
    *,
    allow_ocr_bridge: bool = True,
) -> int:
    """从种子锚点向前延伸模板匹配，可选容忍长模板中的单字 OCR 噪声（绝不跨越数字/金额/填空符）。"""
    n_text = len(text)
    n_tmpl = len(tmpl)
    ti = start_i + seed_len
    tj = start_j + seed_len
    exact_matched = seed_len
    run_since_edit = seed_len
    edits = 0

    while ti < n_text and tj < n_tmpl:
        if text[ti] == tmpl[tj]:
            ti += 1
            tj += 1
            exact_matched += 1
            run_since_edit += 1
            continue
        if (
            not allow_ocr_bridge
            or run_since_edit < _TEMPLATE_BRIDGE_MIN_PREFIX
            or edits >= _TEMPLATE_BRIDGE_MAX_EDITS
            or (edits + 1) * 20 > exact_matched + _TEMPLATE_BRIDGE_RECOVERY
            or _is_bridge_forbidden(text[ti])
            or _is_bridge_forbidden(tmpl[tj])
        ):
            break
        rec = _TEMPLATE_BRIDGE_RECOVERY
        # 优先尝试单字替换 (1, 1)，再尝试单字多认 (1, 0) 与漏认 (0, 1)，且要求后接连续 6 字完全一致
        bridged = False
        for dt, dj in ((1, 1), (1, 0), (0, 1)):
            ni = ti + dt
            nj = tj + dj
            if (
                ni + rec <= n_text
                and nj + rec <= n_tmpl
                and text[ni : ni + rec] == tmpl[nj : nj + rec]
            ):
                ti = ni + rec
                tj = nj + rec
                exact_matched += rec
                run_since_edit = rec
                edits += 1
                bridged = True
                break
        if not bridged:
            break

    return ti - start_i


def find_template_excluded_intervals(
    text: str,
    *,
    template_texts: list[str] | None = None,
    exclude_phrases: list[str] | None = None,
    min_template_span: int = 12,
) -> list[Interval]:
    """忽略排版空白与标点全半角/引号宽度；模板文档额外容忍非数字/非填空处的单字 OCR 噪声。所有区间指向原文。"""
    if not text or not (template_texts or exclude_phrases):
        return []
    text, offsets = _normalize_template_text(text)
    excluded: list[Interval] = []
    for phrase in exclude_phrases or []:
        p, _ = _normalize_template_text(phrase)
        if not p:
            continue
        start = 0
        while True:
            pos = text.find(p, start)
            if pos == -1:
                break
            excluded.append((pos, pos + len(p)))
            start = pos + 1

    # For full template documents, find shared spans >= min_template_span via anchor seeds
    for raw_tmpl in template_texts or []:
        tmpl, _ = _normalize_template_text(raw_tmpl)
        if len(tmpl) < min_template_span or len(text) < min_template_span:
            continue
        seed_len = min(min_template_span, 10)
        seed_index: dict[str, list[int]] = {}
        for idx in range(len(tmpl) - seed_len + 1):
            seed_index.setdefault(tmpl[idx : idx + seed_len], []).append(idx)

        i = 0
        while i <= len(text) - seed_len:
            seed = text[i : i + seed_len]
            positions = seed_index.get(seed)
            if not positions:
                i += 1
                continue
            if len(positions) > _TEMPLATE_MAX_SEED_POSITIONS:
                step_n = len(positions)
                cand_positions = [
                    positions[(k * step_n) // _TEMPLATE_MAX_SEED_POSITIONS]
                    for k in range(_TEMPLATE_MAX_SEED_POSITIONS)
                ]
            else:
                cand_positions = positions
            best_len = 0
            for tpos in cand_positions:
                best_len = max(
                    best_len,
                    _extend_template_match(text, tmpl, i, tpos, seed_len, allow_ocr_bridge=True),
                )
            if best_len >= min_template_span:
                excluded.append((i, i + best_len))
                i += best_len
            else:
                i += 1

    return merge_intervals((offsets[s], offsets[e - 1] + 1) for s, e in excluded)


def _sample_postings(items: list[ShingleOccurrence], limit: int) -> list[ShingleOccurrence]:
    """保留首尾并均匀取样，避免只检查长文档的开头。"""
    if len(items) <= limit or limit == 1:
        return items[:limit]
    return [items[i * (len(items) - 1) // (limit - 1)] for i in range(limit)]


def _candidate_seeds(
    left: dict[int, list[ShingleOccurrence]],
    right: dict[int, list[ShingleOccurrence]],
    df_docs: dict[int, set[str]],
    limit: int,
) -> tuple[list[tuple[int, int]], int]:
    seeds = []
    skipped = 0
    for fp in sorted(left.keys() & right.keys(), key=lambda fp: len(df_docs.get(fp, ()))):
        a, b = left[fp], right[fp]
        product = len(a) * len(b)
        if product > limit:
            # 短侧出现次数少时，把剩余预算留给长侧。按实际未核查组合数报告截断。
            short = min(len(a), len(b), math.isqrt(limit))
            long = limit // short
            cap_a, cap_b = (short, long) if len(a) <= len(b) else (long, short)
            a, b = _sample_postings(a, cap_a), _sample_postings(b, cap_b)
            skipped += product - len(a) * len(b)
        seeds.extend((oa.orig_start, ob.orig_start) for oa in a for ob in b)
    return seeds, skipped


def _verify_exact_original_matches(
    text_a: str,
    text_b: str,
    seed_pairs: list[tuple[int, int]],
    *,
    min_match_chars: int = 25,
    effective_a: list[Interval],
    effective_b: list[Interval],
    utf16_a: Utf16Index,
    utf16_b: Utf16Index,
) -> list[SimilarityMatchSpan]:
    """Expand candidate anchor seeds into verified exact original-text matches (§3.4)."""
    # Keep track of verified diagonal spans (a_start, a_end, b_start, b_end)
    raw_spans: set[tuple[int, int, int, int]] = set()
    visited_diags: dict[int, list[tuple[int, int]]] = {}

    len_a = len(text_a)
    len_b = len(text_b)

    for sa, sb in seed_pairs:
        if sa >= len_a or sb >= len_b:
            continue
        # Align starting position locally if whitespace/punctuation shifted slightly
        if text_a[sa] != text_b[sb]:
            found = False
            for da in range(-2, 3):
                for db in range(-2, 3):
                    na, nb = sa + da, sb + db
                    if 0 <= na < len_a and 0 <= nb < len_b and text_a[na] == text_b[nb]:
                        sa, sb = na, nb
                        found = True
                        break
                if found:
                    break
            if not found:
                continue

        diag = sb - sa
        # Skip if already covered on this diagonal
        if any(cs <= sa < ce for cs, ce in visited_diags.get(diag, [])):
            continue

        # Expand left and right on exact original text
        l_a, l_b = sa, sb
        while l_a > 0 and l_b > 0 and text_a[l_a - 1] == text_b[l_b - 1]:
            l_a -= 1
            l_b -= 1
        r_a, r_b = sa + 1, sb + 1
        while r_a < len_a and r_b < len_b and text_a[r_a] == text_b[r_b]:
            r_a += 1
            r_b += 1

        visited_diags.setdefault(diag, []).append((l_a, r_a))

        # Trim against effective (non-template) ranges on side A, keeping corresponding slices on side B
        valid_a_slices = intersect_intervals([(l_a, r_a)], effective_a)
        for va_s, va_e in valid_a_slices:
            shift = va_s - l_a
            vb_s = l_b + shift
            vb_e = vb_s + (va_e - va_s)
            valid_b_slices = intersect_intervals([(vb_s, vb_e)], effective_b)
            for fb_s, fb_e in valid_b_slices:
                b_shift = fb_s - vb_s
                fa_s = va_s + b_shift
                fa_e = fa_s + (fb_e - fb_s)
                seg = text_a[fa_s:fa_e]
                # Count non-whitespace effective characters
                eff_chars = sum(1 for ch in seg if not ch.isspace())
                if eff_chars >= min_match_chars:
                    raw_spans.add((fa_s, fa_e, fb_s, fb_e))

    # Deduplicate subsumed spans
    sorted_spans = sorted(raw_spans, key=lambda s: (s[0], -(s[1] - s[0]), s[2]))
    matches: list[SimilarityMatchSpan] = []
    for idx, (a_s, a_e, b_s, b_e) in enumerate(sorted_spans, start=1):
        matches.append(
            SimilarityMatchSpan(
                match_id=f"m_{idx}",
                a_start=a_s,
                a_end=a_e,
                b_start=b_s,
                b_end=b_e,
                text_a=text_a[a_s:a_e],
                text_b=text_b[b_s:b_e],
                match_type="MATCH_EXACT",
                utf16_a=utf16_a.span(a_s, a_e),
                utf16_b=utf16_b.span(b_s, b_e),
            )
        )
    return matches


def _count_hit_units(
    matched_intervals: list[Interval], unit_spans: list[tuple[int, int, int]]
) -> tuple[int, int]:
    if not unit_spans:
        return (1 if matched_intervals else 0), 1
    hit = 0
    merged = merge_intervals(matched_intervals)
    for _uidx, us, ue in unit_spans:
        i = bisect_right(merged, us, key=itemgetter(1))
        if us < ue and i < len(merged) and merged[i][0] < ue:
            hit += 1
    return hit, len(unit_spans)


def run_similarity_analysis(
    docs: list[SimilarityDocInput],
    *,
    compare_mode: str = "all_to_all",  # "all_to_all" | "one_to_many"
    exclude_phrases: list[str] | None = None,
    template_exclusion: bool = True,
    min_match_chars: int = 25,
    cjk_k: int = 6,
    latin_k: int = 3,
    winnow_window: int = 6,
    max_postings_per_fp: int = 200,
) -> CorpusSimilarityResult:
    """Run all_to_all or one_to_many similarity with Winnowing, DF downweighting, and template deduction."""
    if max_postings_per_fp < 1:
        raise ValueError("每个指纹的候选组合上限必须为正数")
    template_texts = [
        doc.text[start:end]
        for doc in docs if template_exclusion and doc.role == "exclude"
        for start, end in subtract_intervals([(0, len(doc.text))], doc.barriers)
    ]
    active_phrases = (exclude_phrases or []) if template_exclusion else []

    active_docs = [d for d in docs if d.role != "exclude"]
    target_docs = [d for d in active_docs if d.role == "target"]
    ref_docs = [d for d in active_docs if d.role == "reference"]

    # Build views, template exclusions, shingles, and Winnowing fingerprints per doc
    doc_data: dict[str, dict[str, Any]] = {}
    df_docs: dict[int, set[str]] = {}
    fp_snippet: dict[int, str] = {}

    for d in active_docs:
        full_range = subtract_intervals([(0, len(d.text))], d.barriers)
        excl = [
            (start + lo, start + hi)
            for start, end in full_range
            for lo, hi in find_template_excluded_intervals(
                d.text[start:end], template_texts=template_texts, exclude_phrases=active_phrases
            )
        ]
        eff_ranges = subtract_intervals(full_range, excl)
        view = build_recall_view(d.text)
        occs_all, shingle_set_all = extract_shingles(
            view, cjk_k=cjk_k, latin_k=latin_k, excluded_orig_intervals=d.barriers
        )
        fps_all = winnow_fingerprints(occs_all, window=winnow_window)
        fps, shingle_set_eff = fps_all, shingle_set_all
        if excl:
            occs_eff, shingle_set_eff = extract_shingles(
                view, cjk_k=cjk_k, latin_k=latin_k, excluded_orig_intervals=excl + d.barriers
            )
            fps = winnow_fingerprints(occs_eff, window=winnow_window)

        fp_index: dict[int, list[ShingleOccurrence]] = {}
        for occ in fps:
            fp_index.setdefault(occ.fp, []).append(occ)
            if d.role == "target":
                df_docs.setdefault(occ.fp, set()).add(d.doc_id)
                fp_snippet.setdefault(occ.fp, occ.shingle_text)

        fp_index_all = fp_index
        if excl:
            fp_index_all = {}
            for occ in fps_all:
                fp_index_all.setdefault(occ.fp, []).append(occ)

        doc_data[d.doc_id] = {
            "utf16": d.utf16 or Utf16Index(d.text),
            "excluded": excl,
            "full_range": full_range,
            "eff_ranges": eff_ranges,
            "shingle_set_all": shingle_set_all,
            "shingle_set_eff": shingle_set_eff,
            "fp_index": fp_index,
            "fp_index_all": fp_index_all,
        }

    n_targets = max(len(target_docs), 1)
    # Build shared cluster groups (e.g. 3 of 4 bidding docs sharing abnormal content -> A05)
    cluster_by_docs: dict[tuple[str, ...], list[tuple[float, str]]] = {}
    for fp, doc_set in df_docs.items():
        if len(doc_set) >= 3:
            idf = 1.0 + math.log((n_targets + 1.0) / (len(doc_set) + 1.0))
            key = tuple(sorted(doc_set))
            cluster_by_docs.setdefault(key, []).append((idf, fp_snippet[fp]))

    shared_groups: list[SharedClusterGroup] = []
    for doc_tuple, items in sorted(cluster_by_docs.items(), key=lambda kv: (-len(kv[1]), kv[0])):
        items.sort(key=lambda x: -x[0])
        shared_groups.append(
            SharedClusterGroup(
                snippet=items[0][1],
                doc_ids=list(doc_tuple),
                df=len(doc_tuple),
                idf_weight=round(items[0][0], 4),
            )
        )

    # Determine document pairs per compare_mode (§1.3)
    pair_specs: list[tuple[SimilarityDocInput, SimilarityDocInput]] = []
    if compare_mode == "all_to_all":
        for i in range(len(target_docs)):
            for j in range(i + 1, len(target_docs)):
                pair_specs.append((target_docs[i], target_docs[j]))
    elif compare_mode == "one_to_many":
        for r in ref_docs:
            for t in target_docs:
                pair_specs.append((r, t))
    else:
        raise ValueError(f"Unsupported similarity compare_mode: {compare_mode!r}")

    results: list[PairSimilarityResult] = []
    total_truncated = 0

    def compare(
        doc_a: SimilarityDocInput, doc_b: SimilarityDocInput, *, before: bool,
    ) -> tuple[list[SimilarityMatchSpan], SimilarityMetrics, int]:
        da, db = doc_data[doc_a.doc_id], doc_data[doc_b.doc_id]
        index = "fp_index_all" if before else "fp_index"
        ranges = "full_range" if before else "eff_ranges"
        shingles = "shingle_set_all" if before else "shingle_set_eff"
        seeds, skipped = _candidate_seeds(da[index], db[index], df_docs, max_postings_per_fp)
        matches = _verify_exact_original_matches(
            doc_a.text, doc_b.text, seeds, min_match_chars=min_match_chars,
            effective_a=da[ranges], effective_b=db[ranges],
            utf16_a=da["utf16"], utf16_b=db["utf16"],
        )
        intervals_a = [(m.a_start, m.a_end) for m in matches]
        intervals_b = [(m.b_start, m.b_end) for m in matches]
        hit_ua, sel_ua = _count_hit_units(intervals_a, doc_a.unit_spans)
        hit_ub, sel_ub = _count_hit_units(intervals_b, doc_b.unit_spans)
        metrics = compute_similarity_metrics(
            effective_ranges_a=da[ranges],
            effective_ranges_b=db[ranges],
            matched_intervals_a=intervals_a,
            matched_intervals_b=intervals_b,
            shingles_a=da[shingles],
            shingles_b=db[shingles],
            hit_units_a=hit_ua,
            selected_evaluable_units_a=sel_ua,
            hit_units_b=hit_ub,
            selected_evaluable_units_b=sel_ub,
            longest_contiguous_override=max((m.a_end - m.a_start for m in matches), default=0),
        )
        return matches, metrics, skipped

    for doc_a, doc_b in pair_specs:
        da, db = doc_data[doc_a.doc_id], doc_data[doc_b.doc_id]
        matches_eff, metrics_after, truncated = compare(doc_a, doc_b, before=False)
        metrics_before = metrics_after
        if da["excluded"] or db["excluded"]:
            _, metrics_before, _ = compare(doc_a, doc_b, before=True)

        total_truncated += truncated
        results.append(
            PairSimilarityResult(
                doc_a_id=doc_a.doc_id,
                doc_b_id=doc_b.doc_id,
                matches=matches_eff,
                metrics_after_deduction=metrics_after,
                metrics_before_deduction=metrics_before,
                template_excluded_a=da["excluded"],
                template_excluded_b=db["excluded"],
                truncated_postings=truncated,
            )
        )

    return CorpusSimilarityResult(
        pairs=results,
        shared_groups=shared_groups,
        truncated_postings_total=total_truncated,
    )
