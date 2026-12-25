"""Exact Multi-Index Hashing (MIH) & vectorized visual candidate index for large image libraries.

Guarantees 100% exact recall (zero false negatives) relative to brute-force PDQ-256 / Dihedral-8
comparison within any configured Hamming distance threshold, while avoiding O(N^2) pairwise scans.

References:
- Norouzi, Punjani, Fleet (CVPR 2012): Fast Search in Hamming Space with Multi-Index Hashing.
"""

from __future__ import annotations

import time
from collections import defaultdict
from dataclasses import dataclass
from typing import Any

import numpy as np

# Precomputed 8-bit popcount lookup table for fast NumPy vectorized Hamming distance
_POPCOUNT_LUT = np.array([i.bit_count() for i in range(256)], dtype=np.uint8)


def _hex256_to_u64x4(hex_str: str) -> tuple[int, int, int, int]:
    val = int(hex_str, 16)
    return (
        (val >> 192) & 0xFFFFFFFFFFFFFFFF,
        (val >> 128) & 0xFFFFFFFFFFFFFFFF,
        (val >> 64) & 0xFFFFFFFFFFFFFFFF,
        val & 0xFFFFFFFFFFFFFFFF,
    )


def _build_chunk_layout(num_chunks: int, total_bits: int = 256) -> list[tuple[int, int, int]]:
    """Partition total_bits into num_chunks disjoint bit-slices: [(shift, mask, width), ...]."""
    base, rem = divmod(total_bits, num_chunks)
    layout: list[tuple[int, int, int]] = []
    shift = 0
    for idx in range(num_chunks):
        width = base + (1 if idx < rem else 0)
        mask = (1 << width) - 1
        layout.append((shift, mask, width))
        shift += width
    return layout


@dataclass(frozen=True)
class IndexedVisualEntry:
    entry_id: int
    doc_id: str
    page_index: int
    width: int
    height: int
    digest: str
    thumbnail_digest: str
    pdq_int: int
    quality: int
    variants: tuple[tuple[str, int], ...]
    is_blank: bool = False


@dataclass(frozen=True)
class VisualIndexStats:
    strategy: str
    indexed_pages: int
    total_possible_page_pairs: int
    candidate_page_pairs: int
    pruning_ratio: float
    build_ms: float
    query_ms: float

    def to_dict(self) -> dict[str, Any]:
        return {
            "strategy": self.strategy,
            "indexed_pages": self.indexed_pages,
            "total_possible_page_pairs": self.total_possible_page_pairs,
            "candidate_page_pairs": self.candidate_page_pairs,
            "pruning_ratio": round(self.pruning_ratio, 6),
            "build_ms": round(self.build_ms, 2),
            "query_ms": round(self.query_ms, 2),
        }


class VisualHashIndex:
    """Lossless Multi-Index Hashing (MIH) index for 256-bit PDQ + exact pixel/thumbnail recall.

    Strategy selection by Hamming radius `r = max_distance`:
    - r == 0: 1 table (exact 256-bit lookup).
    - 1 <= r <= 20: m = r + 1 disjoint chunks (12-128 bits each), exact 0-error pigeonhole lookup.
    - 21 <= r <= 31: m = 16 disjoint 16-bit chunks, Norouzi MIH (1-bit flip in first r-15 chunks,
      0-bit exact in remaining chunks).
    - r >= 32: NumPy vectorized 4x uint64 XOR + popcount scan.
    """

    def __init__(self, *, max_distance: int = 16) -> None:
        self.max_distance = max(0, min(256, int(max_distance)))
        self.entries: list[IndexedVisualEntry] = []

        self._exact_digest: dict[tuple[int, int, str], list[int]] = defaultdict(list)
        self._thumb_digest: dict[str, list[int]] = defaultdict(list)
        self._zero_quality_ids: list[int] = []

        # MIH tables (used when 0 <= max_distance <= 31)
        if self.max_distance == 0:
            self._mode = "mih_exact"
            self._layout = _build_chunk_layout(1)
            self._one_flip_tables = 0
        elif self.max_distance <= 20:
            self._mode = "mih_pigeonhole"
            self._layout = _build_chunk_layout(self.max_distance + 1)
            self._one_flip_tables = 0
        elif self.max_distance <= 31:
            self._mode = "mih_1flip"
            self._layout = _build_chunk_layout(16)
            self._one_flip_tables = (self.max_distance - 16) + 1
        else:
            self._mode = "numpy_vectorized"
            self._layout = []
            self._one_flip_tables = 0

        self._tables: list[dict[int, list[int]]] = [defaultdict(list) for _ in self._layout]
        self._u64_matrix: np.ndarray | None = None
        self._dirty_matrix = False
        self.build_ms: float = 0.0

    @property
    def strategy(self) -> str:
        return self._mode

    def add(
        self,
        *,
        doc_id: str,
        page_index: int,
        width: int,
        height: int,
        digest: str,
        thumbnail_digest: str,
        pdq_hex: str,
        quality: int,
        candidates: dict[str, str],
        is_blank: bool = False,
    ) -> int:
        t0 = time.perf_counter()
        eid = len(self.entries)
        pdq_int = int(pdq_hex, 16)
        parsed_variants = tuple((name, int(h, 16)) for name, h in candidates.items())
        entry = IndexedVisualEntry(
            entry_id=eid,
            doc_id=doc_id,
            page_index=page_index,
            width=width,
            height=height,
            digest=digest,
            thumbnail_digest=thumbnail_digest,
            pdq_int=pdq_int,
            quality=quality,
            variants=parsed_variants,
            is_blank=is_blank,
        )
        self.entries.append(entry)

        if not is_blank:
            self._exact_digest[(width, height, digest)].append(eid)
            self._thumb_digest[thumbnail_digest].append(eid)
            if quality <= 0:
                self._zero_quality_ids.append(eid)

            for t_idx, (shift, mask, _) in enumerate(self._layout):
                chunk = (pdq_int >> shift) & mask
                self._tables[t_idx][chunk].append(eid)

        self._dirty_matrix = True
        self.build_ms += (time.perf_counter() - t0) * 1000.0
        return eid

    def _ensure_u64_matrix(self) -> np.ndarray:
        if self._u64_matrix is None or self._dirty_matrix:
            if not self.entries:
                self._u64_matrix = np.zeros((0, 4), dtype=np.uint64)
            else:
                self._u64_matrix = np.array(
                    [_hex256_to_u64x4(f"{e.pdq_int:064x}") for e in self.entries],
                    dtype=np.uint64,
                )
            self._dirty_matrix = False
        return self._u64_matrix

    def _mih_candidates_for_hash(self, query_int: int, out_set: set[int]) -> None:
        if self._mode == "numpy_vectorized":
            mat = self._ensure_u64_matrix()
            if mat.shape[0] == 0:
                return
            q_arr = np.array(_hex256_to_u64x4(f"{query_int:064x}"), dtype=np.uint64)
            xor_bytes = np.bitwise_xor(mat, q_arr).view(np.uint8).reshape(mat.shape[0], 32)
            dists = _POPCOUNT_LUT[xor_bytes].sum(axis=1)
            hits = np.flatnonzero(dists <= self.max_distance)
            out_set.update(int(i) for i in hits)
            return

        tables = self._tables
        one_flip_limit = self._one_flip_tables
        for t_idx, (shift, mask, width) in enumerate(self._layout):
            chunk = (query_int >> shift) & mask
            tbl = tables[t_idx]
            bucket = tbl.get(chunk)
            if bucket:
                out_set.update(bucket)
            if t_idx < one_flip_limit:
                for bit in range(width):
                    flipped = tbl.get(chunk ^ (1 << bit))
                    if flipped:
                        out_set.update(flipped)

    def query_entry_candidates(
        self,
        *,
        width: int,
        height: int,
        digest: str,
        thumbnail_digest: str,
        quality: int,
        variants: tuple[tuple[str, int], ...],
        exclude_doc_id: str | None = None,
        min_entry_id: int = 0,
        is_blank: bool = False,
    ) -> list[int]:
        """Return verified candidate entry_ids matching exact, thumbnail, paired zero-quality, or Hamming <= max_distance."""
        if is_blank:
            return []
        raw_cands: set[int] = set()

        exact_hits = self._exact_digest.get((width, height, digest))
        if exact_hits:
            raw_cands.update(exact_hits)

        thumb_hits = self._thumb_digest.get(thumbnail_digest)
        if thumb_hits:
            raw_cands.update(thumb_hits)

        # 低梯度图（quality <= 0）仅与同为低梯度的非空页互核，不再与高梯度正文页全量交叉爆炸。
        if quality <= 0 and self._zero_quality_ids:
            raw_cands.update(self._zero_quality_ids)

        for _, v_int in variants:
            self._mih_candidates_for_hash(v_int, raw_cands)

        verified: list[int] = []
        max_d = self.max_distance
        entries = self.entries
        for eid in raw_cands:
            if eid < min_entry_id:
                continue
            target = entries[eid]
            if target.is_blank:
                continue
            if exclude_doc_id is not None and target.doc_id == exclude_doc_id:
                continue
            if (
                (width, height) == (target.width, target.height)
                and digest == target.digest
            ) or thumbnail_digest == target.thumbnail_digest or (quality <= 0 and target.quality <= 0):
                verified.append(eid)
                continue
            t_pdq = target.pdq_int
            if any((v_int ^ t_pdq).bit_count() <= max_d for _, v_int in variants):
                verified.append(eid)

        verified.sort()
        return verified

    def find_all_to_all_pairs(
        self,
        *,
        doc_order: dict[str, int],
    ) -> tuple[dict[tuple[str, str], list[tuple[int, int]]], VisualIndexStats]:
        """Recall all matching (page_a, page_b) pairs across distinct documents in O(P * k) time."""
        t0 = time.perf_counter()
        grouped: dict[tuple[str, str], set[tuple[int, int]]] = defaultdict(set)
        total_cands = 0

        for entry in self.entries:
            if entry.is_blank:
                continue
            hits = self.query_entry_candidates(
                width=entry.width,
                height=entry.height,
                digest=entry.digest,
                thumbnail_digest=entry.thumbnail_digest,
                quality=entry.quality,
                variants=entry.variants,
                exclude_doc_id=entry.doc_id,
                min_entry_id=entry.entry_id + 1,
                is_blank=entry.is_blank,
            )
            total_cands += len(hits)
            for hid in hits:
                other = self.entries[hid]
                if doc_order[entry.doc_id] <= doc_order[other.doc_id]:
                    grouped[(entry.doc_id, other.doc_id)].add((entry.page_index, other.page_index))
                else:
                    grouped[(other.doc_id, entry.doc_id)].add((other.page_index, entry.page_index))

        query_ms = (time.perf_counter() - t0) * 1000.0
        n = len(self.entries)
        total_possible = n * (n - 1) // 2
        pruning = 1.0 - (total_cands / total_possible) if total_possible > 0 else 0.0
        result = {pair_key: sorted(page_pairs) for pair_key, page_pairs in grouped.items()}
        stats = VisualIndexStats(
            strategy=self._mode,
            indexed_pages=n,
            total_possible_page_pairs=total_possible,
            candidate_page_pairs=total_cands,
            pruning_ratio=max(0.0, pruning),
            build_ms=self.build_ms,
            query_ms=query_ms,
        )
        return result, stats

    def find_one_to_many_pairs(
        self,
        query_entries: list[IndexedVisualEntry],
    ) -> tuple[dict[tuple[str, str], list[tuple[int, int]]], VisualIndexStats]:
        """Recall all matching (ref_page, target_page) pairs between indexed refs and query targets."""
        t0 = time.perf_counter()
        grouped: dict[tuple[str, str], set[tuple[int, int]]] = defaultdict(set)
        total_cands = 0

        for q in query_entries:
            if q.is_blank:
                continue
            hits = self.query_entry_candidates(
                width=q.width,
                height=q.height,
                digest=q.digest,
                thumbnail_digest=q.thumbnail_digest,
                quality=q.quality,
                variants=q.variants,
                exclude_doc_id=q.doc_id,
                min_entry_id=0,
                is_blank=q.is_blank,
            )
            total_cands += len(hits)
            for hid in hits:
                ref = self.entries[hid]
                grouped[(ref.doc_id, q.doc_id)].add((ref.page_index, q.page_index))

        query_ms = (time.perf_counter() - t0) * 1000.0
        total_possible = len(self.entries) * len(query_entries)
        pruning = 1.0 - (total_cands / total_possible) if total_possible > 0 else 0.0
        result = {pair_key: sorted(page_pairs) for pair_key, page_pairs in grouped.items()}
        stats = VisualIndexStats(
            strategy=self._mode,
            indexed_pages=len(self.entries),
            total_possible_page_pairs=total_possible,
            candidate_page_pairs=total_cands,
            pruning_ratio=max(0.0, pruning),
            build_ms=self.build_ms,
            query_ms=query_ms,
        )
        return result, stats


def build_visual_clusters(pairs_payload: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Group visually matching/candidate documents into connected-component clusters via Union-Find."""
    parent: dict[str, str] = {}

    def find(x: str) -> str:
        while parent.get(x, x) != x:
            parent[x] = parent.get(parent[x], parent[x])
            x = parent[x]
        return x

    def union(a: str, b: str) -> None:
        ra, rb = find(a), find(b)
        if ra != rb:
            if ra < rb:
                parent[rb] = ra
            else:
                parent[ra] = rb

    edges: list[tuple[str, str, bool, float]] = []
    for p in pairs_payload:
        vis = (p.get("metrics") or {}).get("visual_summary")
        if not isinstance(vis, dict):
            continue
        exact_n = int(vis.get("exact_matches") or 0)
        cand_n = int(vis.get("candidate_matches") or 0)
        if exact_n == 0 and cand_n == 0:
            continue
        a_id = str(p["input_a_id"])
        b_id = str(p["input_b_id"])
        parent.setdefault(a_id, a_id)
        parent.setdefault(b_id, b_id)
        union(a_id, b_id)
        edges.append((a_id, b_id, cand_n == 0 and exact_n > 0, float(vis.get("max_similarity") or 0.0)))

    if not edges:
        return []

    members_by_root: dict[str, set[str]] = defaultdict(set)
    exact_by_root: dict[str, bool] = {}
    min_sim_by_root: dict[str, float] = {}
    for a_id, b_id, is_exact, sim in edges:
        root = find(a_id)
        members_by_root[root].add(a_id)
        members_by_root[root].add(b_id)
        exact_by_root[root] = exact_by_root.get(root, True) and is_exact
        min_sim_by_root[root] = min(min_sim_by_root.get(root, 1.0), sim)

    clusters: list[dict[str, Any]] = []
    ordered_roots = sorted(members_by_root.keys(), key=lambda r: (-len(members_by_root[r]), r))
    for idx, root in enumerate(ordered_roots, start=1):
        members = sorted(members_by_root[root])
        clusters.append(
            {
                "cluster_id": f"vcls_{idx:03d}",
                "size": len(members),
                "exact_only": exact_by_root.get(root, False),
                "min_similarity": round(min_sim_by_root.get(root, 0.0), 4),
                "representative_id": members[0],
                "input_ids": members,
            }
        )
    return clusters
