"""比对原始分辨率的页面，区分视觉候选、已核实证据和未核查范围。"""

from __future__ import annotations

import hashlib
import io
from dataclasses import dataclass
from typing import Any

import numpy as np
from PIL import Image

from backend.pipeline.visual import (
    _dilated_pixel_diff_mask,
    bits_to_hex,
    compute_dct64_fallback,
    compute_pdq,
    compute_pdq_dihedral,
    compute_pixel_diff_count,
    has_visible_content,
    register_pages_affine,
)
from backend.pipeline.visual_index import VisualHashIndex
from backend.storage.artifacts import ArtifactStore


@dataclass(frozen=True)
class VisualPage:
    path: str
    width: int
    height: int
    digest: str
    pdq: str
    quality: int
    candidates: dict[str, str]
    thumbnail_digest: str
    is_blank: bool = False


def store_page(
    store: ArtifactStore, domain: str, blob: str, page: int, pixels: np.ndarray, algorithm: str
) -> VisualPage:
    # 预览缩略图无法保留细笔画。核查与复核均使用无损、原始分辨率的 RGB。
    data = io.BytesIO()
    image = Image.fromarray(pixels)
    # compress_level=1 保持 100% 无损逐像素一致，同时将批量页面落盘速度提升 4~5 倍。
    image.save(data, format="PNG", compress_level=1)
    # 规则图形的 PDQ 系数可能集中在中位数附近，微小改动也会翻转多位。
    thumbnail = image.resize((16, 16), Image.Resampling.BOX)
    thumbnail_digest = hashlib.sha256(thumbnail.tobytes()).hexdigest()
    digest = hashlib.sha256(pixels.tobytes()).hexdigest()
    height, width = pixels.shape[:2]
    path, _ = store.store_artifact(
        domain, f"prev_{blob}_p{page}", f"{width}x{height}_{digest[:24]}.png", data.getvalue()
    )
    if algorithm == "pdq256_dihedral":
        hashes, quality = compute_pdq_dihedral(pixels)
        variants = {name: bits_to_hex(bits) for name, bits in hashes.items()}
        pdq_hex = variants.get("rot0") or variants.get("native_0") or next(iter(variants.values()))
    else:
        pdq = compute_pdq(pixels)
        pdq_hex = pdq.hex_digest
        quality = pdq.quality
        if algorithm == "dct64":
            variants = {"rot0": bits_to_hex(compute_dct64_fallback(pixels)[1])}
        else:
            variants = {"rot0": pdq_hex}
    is_blank = not has_visible_content(pixels)
    return VisualPage(
        path, width, height, digest, pdq_hex, quality, variants, thumbnail_digest, is_blank=is_blank
    )


def read_pixels(store: ArtifactStore, page: VisualPage) -> np.ndarray:
    with Image.open(io.BytesIO(store.read_relpath(page.path))) as image:
        pixels = np.asarray(image.convert("RGB"))
    if pixels.shape[:2] != (page.height, page.width) or (
        hashlib.sha256(pixels.tobytes()).hexdigest() != page.digest
    ):
        raise ValueError("视觉工件校验失败")
    return pixels


def _compare(
    store: ArtifactStore, a: VisualPage, b: VisualPage, *, similarity: bool, config: dict[str, Any]
) -> tuple[str | None, str | None, dict[str, Any]]:
    same_size = (a.width, a.height) == (b.width, b.height)
    same_pixels = same_size and a.digest == b.digest
    info: dict[str, Any] = {"preview_a": a.path, "preview_b": b.path}
    if not similarity:
        if not same_size:
            left, right = read_pixels(store, a), read_pixels(store, b)
            reg, aligned_b, valid_mask = register_pages_affine(left, right)
            info["registration"] = reg.to_dict()
            if not reg.reliable or aligned_b is None or valid_mask is None:
                return None, "VISUAL_ALIGNMENT_UNCERTAIN", info
            diff_mask = _dilated_pixel_diff_mask(left, aligned_b, valid_mask, tolerance=32)
            count = int(np.count_nonzero(diff_mask))
            info["changed_pixels"] = count
            info["non_overlap_pixels"] = reg.non_overlap_pixels
            info["pdq_distance"] = (int(a.pdq, 16) ^ int(b.pdq, 16)).bit_count()
            if count == 0 and reg.non_overlap_pixels == 0:
                return None, None, info
            return "VISUAL_DIFF", None, info
        if same_pixels:
            return None, None, info
        left, right = read_pixels(store, a), read_pixels(store, b)
        # 分块计算，避免大图的临时差分矩阵占满内存。
        count = sum(
            compute_pixel_diff_count(left[y : y + 256], right[y : y + 256])
            for y in range(0, a.height, 256)
        )
        info["changed_pixels"] = count
        info["pdq_distance"] = (int(a.pdq, 16) ^ int(b.pdq, 16)).bit_count()
        return "VISUAL_DIFF", None, info

    # 查重模式下空白分隔页不含有效视觉信息，不能与其他页或另一空白页产生误召回。
    if a.is_blank or b.is_blank:
        return None, None, info
    if same_pixels:
        info["visual_similarity"] = 1.0
        return "MATCH_EXACT", None, info
    algorithm = config["candidate_algorithm"]
    if algorithm == "none":
        return None, "VISUAL_CANDIDATES_DISABLED", info
    target = b.candidates["rot0"] if algorithm == "dct64" else b.pdq
    distance = min((int(v, 16) ^ int(target, 16)).bit_count() for v in a.candidates.values())
    bit_width = 64.0 if algorithm == "dct64" else 256.0
    sim_score = round(max(0.0, 1.0 - distance / bit_width), 4)
    info.update(algorithm=algorithm, distance=distance, visual_similarity=sim_score)
    info["same_thumbnail"] = a.thumbnail_digest == b.thumbnail_digest
    both_zero_quality = a.quality <= 0 and b.quality <= 0
    if (
        not info["same_thumbnail"]
        and algorithm != "dct64"
        and distance > config["pdq_distance_threshold"]
        and not both_zero_quality
    ):
        return None, None, info
    if algorithm == "pdq256_dihedral":
        pixels = read_pixels(store, a)
        for base in (pixels, np.fliplr(pixels)):
            for k in range(4):
                rotated = np.rot90(base, k)
                if (
                    rotated.shape[:2] == (b.height, b.width)
                    and hashlib.sha256(rotated.tobytes()).hexdigest() == b.digest
                ):
                    info.update(rotation=k * 90, mirrored=base is not pixels, visual_similarity=1.0)
                    return "MATCH_EXACT", None, info
    # 近似指纹可能碰撞，不能据此宣称已核实相同或排除相似。
    return "NEEDS_REVIEW", "VISUAL_CANDIDATE_UNVERIFIED", info


def _pdq_distance(a: VisualPage, b: VisualPage) -> int:
    return (int(a.pdq, 16) ^ int(b.pdq, 16)).bit_count()


def align_visual_pages_dp(
    left: dict[int, VisualPage],
    right: dict[int, VisualPage],
    *,
    max_distance: int = 84,
) -> tuple[list[tuple[int, int]], list[int], list[int], bool]:
    """Monotone Needleman-Wunsch DP page alignment so inserted/deleted pages don't shift every subsequent page.

    Returns (matched_pairs, only_in_a, only_in_b, used_dp).
    """
    pages_a = sorted(left.keys())
    pages_b = sorted(right.keys())
    if not pages_a or not pages_b:
        return [], pages_a, pages_b, False

    # Fast path: identical page index sets with single page or coherent diagonal stay 1:1
    if pages_a == pages_b:
        if len(pages_a) <= 1:
            return [(p, p) for p in pages_a], [], [], False
        diagonal_ok = all(
            left[p].digest == right[p].digest
            or left[p].thumbnail_digest == right[p].thumbnail_digest
            or _pdq_distance(left[p], right[p]) <= max_distance
            for p in pages_a
        )
        if diagonal_ok:
            return [(p, p) for p in pages_a], [], [], False

    n, m = len(pages_a), len(pages_b)

    def _pair_score(ia: int, ib: int) -> float | None:
        pa, pb = left[pages_a[ia]], right[pages_b[ib]]
        tie = 0.001 * abs(ia - ib)
        if (pa.width, pa.height) == (pb.width, pb.height) and pa.digest == pb.digest:
            return 2.0 - tie
        if pa.thumbnail_digest == pb.thumbnail_digest:
            return 1.65 - tie
        dist = _pdq_distance(pa, pb)
        if dist <= max_distance and (min(pa.quality, pb.quality) > 0 or dist <= 32):
            return 1.0 + (1.0 - dist / 256.0) - tie
        return None

    dp = [[0.0] * (m + 1) for _ in range(n + 1)]
    bt = [[0] * (m + 1) for _ in range(n + 1)]  # 1=diag(match), 2=up(only_a), 3=left(only_b)
    for r in range(1, n + 1):
        for c in range(1, m + 1):
            best = dp[r - 1][c]
            choice = 2
            if dp[r][c - 1] > best:
                best = dp[r][c - 1]
                choice = 3
            sc = _pair_score(r - 1, c - 1)
            if sc is not None and dp[r - 1][c - 1] + sc > best:
                best = dp[r - 1][c - 1] + sc
                choice = 1
            dp[r][c] = best
            bt[r][c] = choice

    matched: list[tuple[int, int]] = []
    used_a: set[int] = set()
    used_b: set[int] = set()
    r, c = n, m
    while r > 0 and c > 0:
        if bt[r][c] == 1:
            pa_num, pb_num = pages_a[r - 1], pages_b[c - 1]
            matched.append((pa_num, pb_num))
            used_a.add(pa_num)
            used_b.add(pb_num)
            r -= 1
            c -= 1
        elif bt[r][c] == 2:
            r -= 1
        else:
            c -= 1
    matched.reverse()

    # Safeguard: if identical page counts have zero PDQ matches (completely rewritten pages), fall back to 1:1
    if pages_a == pages_b and not matched:
        return [(p, p) for p in pages_a], [], [], False

    only_a = [p for p in pages_a if p not in used_a]
    only_b = [p for p in pages_b if p not in used_b]
    shifted = any(pa != pb for pa, pb in matched) or bool(only_a) or bool(only_b)
    return matched, only_a, only_b, shifted


def compare_pages_detailed(
    store: ArtifactStore,
    left: dict[int, VisualPage],
    right: dict[int, VisualPage],
    input_a: str,
    input_b: str,
    prefix: str,
    *,
    similarity: bool,
    config: dict[str, Any],
    candidate_page_pairs: list[tuple[int, int]] | None = None,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], dict[str, Any]]:
    evidence, gaps = [], []
    summary: dict[str, Any] = {
        "exact_matches": 0,
        "candidate_matches": 0,
        "diff_pages": 0,
        "max_similarity": 0.0,
        "best_pair": None,
        "aligned_pairs": [],
        "only_in_a": [],
        "only_in_b": [],
        "used_dp_alignment": False,
    }
    if not left or not right:
        return (
            [],
            [
                {
                    "input_id": key,
                    "page": None,
                    "channel": "visual",
                    "reason": "MISSING_VISUAL_BASELINE_CROSS_FORMAT",
                }
                for key in (input_a, input_b)
            ],
            summary,
        )
    if similarity:
        algorithm = config.get("candidate_algorithm", "pdq256")
        if candidate_page_pairs is not None:
            pairs = list(candidate_page_pairs)
        elif algorithm in ("pdq256", "pdq256_dihedral") and len(left) * len(right) >= 64:
            # Automatically accelerate large multi-page doc pairs with lossless MIH recall
            idx = VisualHashIndex(max_distance=int(config.get("pdq_distance_threshold", 16)))
            for j, pb in sorted(right.items()):
                idx.add(
                    doc_id=input_b,
                    page_index=j,
                    width=pb.width,
                    height=pb.height,
                    digest=pb.digest,
                    thumbnail_digest=pb.thumbnail_digest,
                    pdq_hex=pb.pdq,
                    quality=pb.quality,
                    candidates=pb.candidates,
                    is_blank=pb.is_blank,
                )
            pairs = []
            for i, pa in sorted(left.items()):
                variants = tuple((k, int(v, 16)) for k, v in pa.candidates.items())
                hits = idx.query_entry_candidates(
                    width=pa.width,
                    height=pa.height,
                    digest=pa.digest,
                    thumbnail_digest=pa.thumbnail_digest,
                    quality=pa.quality,
                    variants=variants,
                    is_blank=pa.is_blank,
                )
                for hid in hits:
                    pairs.append((i, idx.entries[hid].page_index))
        else:
            pairs = [(i, j) for i in sorted(left) for j in sorted(right)]
    else:
        max_dist = int(config.get("page_align_max_distance", 84))
        pairs, only_a, only_b, used_dp = align_visual_pages_dp(left, right, max_distance=max_dist)
        summary["aligned_pairs"] = [[i, j] for i, j in pairs]
        summary["only_in_a"] = only_a
        summary["only_in_b"] = only_b
        summary["used_dp_alignment"] = used_dp
        for key, pages in ((input_a, only_a), (input_b, only_b)):
            for page in sorted(pages):
                gaps.append(
                    {
                        "input_id": key,
                        "page": page,
                        "channel": "visual",
                        "reason": "UNPAIRED_VISUAL_PAGE",
                    }
                )

    for i, j in pairs:
        kind, reason, info = _compare(
            store, left[i], right[j], similarity=similarity, config=config
        )
        if reason:
            for key, page in ((input_a, i), (input_b, j)):
                gaps.append({"input_id": key, "page": page, "channel": "visual", "reason": reason})
        if similarity:
            vis_sim = float(info.get("visual_similarity") or 0.0)
            if vis_sim > summary["max_similarity"]:
                summary["max_similarity"] = vis_sim
                summary["best_pair"] = [i, j]
        if not kind:
            continue
        if kind == "MATCH_EXACT":
            summary["exact_matches"] += 1
        elif kind == "NEEDS_REVIEW":
            summary["candidate_matches"] += 1
        elif kind == "VISUAL_DIFF":
            summary["diff_pages"] += 1
        reg = info.get("registration") if isinstance(info.get("registration"), dict) else None
        shift_note = f"（感知对齐：A 第 {i} 页 ↔ B 第 {j} 页）" if (not similarity and i != j) else ""
        if kind == "VISUAL_DIFF" and reg and reg.get("method") == "affine_block_ncc":
            overlap_pct = float(reg.get("overlap_ratio", 0.0)) * 100.0
            err = reg.get("reprojection_error_px")
            err_s = f"，误差 {err:.2f} px" if isinstance(err, (int, float)) else ""
            non_ov = int(info.get("non_overlap_pixels", 0))
            tail = f"，另有 {non_ov} 个未重叠像素" if non_ov > 0 else ""
            explanation = (
                f"仿射配准后{shift_note}（重叠率 {overlap_pct:.1f}%{err_s}）检测到 "
                f"{info.get('changed_pixels')} 个显著差异像素{tail}，请对照原图或叠图复核。"
            )
        else:
            sim_pct = info.get("visual_similarity")
            sim_tail = f"（感知相似度 {float(sim_pct) * 100:.1f}%）" if isinstance(sim_pct, (int, float)) else ""
            explanation = {
                "VISUAL_DIFF": f"同坐标原图{shift_note}有 {info.get('changed_pixels')} 个像素不同，请对照原图复核。",
                "MATCH_EXACT": "原图像素一致（含方向归一化）。",
                "NEEDS_REVIEW": f"视觉候选需人工复核{sim_tail}。",
            }[kind]
        evidence.append(
            {
                "evidence_id": f"{prefix}_vis_{i}_{j}",
                "event_id": f"vis_{i}_{j}",
                "channel": "visual",
                "evidence_type": kind,
                "explanation": explanation,
                "anchors": [
                    {"side": "A", "input_id": input_a, "unit_index": i, "granularity": "region"},
                    {"side": "B", "input_id": input_b, "unit_index": j, "granularity": "region"},
                ],
                "source_info": info,
            }
        )
    return evidence, gaps, summary


def compare_pages(
    store: ArtifactStore,
    left: dict[int, VisualPage],
    right: dict[int, VisualPage],
    input_a: str,
    input_b: str,
    prefix: str,
    *,
    similarity: bool,
    config: dict[str, Any],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    evidence, gaps, _ = compare_pages_detailed(
        store, left, right, input_a, input_b, prefix, similarity=similarity, config=config
    )
    return evidence, gaps
