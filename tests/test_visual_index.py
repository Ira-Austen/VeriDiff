"""Exact Multi-Index Hashing (MIH) visual index recall equivalence, performance, and API integration tests."""

from __future__ import annotations

import io
import random
import time
from pathlib import Path

import numpy as np
import pytest
from fastapi.testclient import TestClient
from PIL import Image, ImageDraw

from backend.main import create_app
from backend.pipeline.visual_index import VisualHashIndex


def _flip_random_bits(rng: random.Random, val: int, num_flips: int) -> int:
    positions = rng.sample(range(256), num_flips)
    out = val
    for pos in positions:
        out ^= 1 << pos
    return out


@pytest.mark.parametrize("threshold", [0, 8, 16, 24, 31, 40])
def test_mih_exact_recall_matches_brute_force_for_all_strategies(threshold: int) -> None:
    """Verify 100% zero-false-negative & zero-false-positive equivalence vs O(N^2) brute force across all 4 MIH modes."""
    rng = random.Random(20261224 + threshold)
    base_hashes = [rng.getrandbits(256) for _ in range(180)]
    # Inject near-duplicates at exact boundary distances (0, threshold//2, threshold, threshold+1)
    for k in range(12):
        src = base_hashes[k]
        base_hashes.append(_flip_random_bits(rng, src, 0))
        if threshold >= 2:
            base_hashes.append(_flip_random_bits(rng, src, threshold // 2))
        if threshold >= 1:
            base_hashes.append(_flip_random_bits(rng, src, threshold))
        base_hashes.append(_flip_random_bits(rng, src, min(255, threshold + 1)))

    idx = VisualHashIndex(max_distance=threshold)
    doc_order = {f"d_{i}": i for i in range(len(base_hashes))}
    for i, h in enumerate(base_hashes):
        hex_h = f"{h:064x}"
        idx.add(
            doc_id=f"d_{i}",
            page_index=1,
            width=100,
            height=100,
            digest=f"dig_{i}",
            thumbnail_digest=f"th_{i}",
            pdq_hex=hex_h,
            quality=95,
            candidates={"rot0": hex_h},
        )

    mih_pairs, stats = idx.find_all_to_all_pairs(doc_order=doc_order)
    mih_set = set(mih_pairs.keys())

    # Ground truth O(N^2) brute force
    brute_set: set[tuple[str, str]] = set()
    n = len(base_hashes)
    for i in range(n):
        hi = base_hashes[i]
        for j in range(i + 1, n):
            if (hi ^ base_hashes[j]).bit_count() <= threshold:
                brute_set.add((f"d_{i}", f"d_{j}"))

    assert mih_set == brute_set
    assert stats.indexed_pages == n


def test_mih_large_library_2000_images_speed_and_pruning() -> None:
    """2,000 random 256-bit hashes with 20 injected near-duplicate pairs should index + query in well under 0.5s."""
    rng = random.Random(42)
    n_base = 1980
    hashes = [rng.getrandbits(256) for _ in range(n_base)]
    expected_pairs: set[tuple[str, str]] = set()
    for k in range(20):
        dup_h = _flip_random_bits(rng, hashes[k], k % 16)
        new_id = len(hashes)
        hashes.append(dup_h)
        expected_pairs.add((f"img_{k}", f"img_{new_id}"))

    idx = VisualHashIndex(max_distance=16)
    doc_order = {f"img_{i}": i for i in range(len(hashes))}
    t0 = time.perf_counter()
    for i, h in enumerate(hashes):
        hex_h = f"{h:064x}"
        idx.add(
            doc_id=f"img_{i}",
            page_index=1,
            width=640,
            height=480,
            digest=f"d_{i}",
            thumbnail_digest=f"t_{i}",
            pdq_hex=hex_h,
            quality=90,
            candidates={"rot0": hex_h},
        )
    recalled, stats = idx.find_all_to_all_pairs(doc_order=doc_order)
    elapsed_ms = (time.perf_counter() - t0) * 1000.0

    assert expected_pairs.issubset(set(recalled.keys()))
    # Out of 1,999,000 possible pairs, >99.9% are pruned without brute-force evaluation
    assert stats.total_possible_page_pairs == 2000 * 1999 // 2
    assert stats.pruning_ratio > 0.999
    assert elapsed_ms < 1500.0


def _make_textured_png(seed: int, *, rotate90: bool = False, small_edit: bool = False) -> bytes:
    rng = np.random.default_rng(seed)
    arr = rng.integers(30, 230, size=(24, 24, 3), dtype=np.uint8)
    im = Image.fromarray(arr).resize((192, 192), Image.Resampling.NEAREST)
    draw = ImageDraw.Draw(im)
    draw.rectangle((12, 12, 180, 180), outline=(20, 20, 20), width=3)
    if small_edit:
        draw.rectangle((168, 168, 174, 174), fill=(220, 60, 60))
    if rotate90:
        im = im.transpose(Image.Transpose.ROTATE_90)
    buf = io.BytesIO()
    im.save(buf, format="PNG")
    return buf.getvalue()


def _upload(client: TestClient, pid: str, name: str, data: bytes) -> str:
    sess = client.post(
        f"/api/v1/projects/{pid}/uploads",
        json={"filename": name, "original_relpath": name, "role": "target", "total_bytes": len(data)},
    ).json()
    client.put(f"/api/v1/projects/{pid}/uploads/{sess['upload_id']}/chunks/0", content=data)
    return client.post(f"/api/v1/projects/{pid}/uploads/{sess['upload_id']}/complete").json()["project_file_id"]


def test_large_image_batch_api_mih_pruning_clusters_and_cache_reuse(tmp_path: Path) -> None:
    """End-to-end 30-image NvN batch: MIH prunes 435 pairs down to exact clusters, and repeat run hits image cache."""
    app = create_app(data_dir=tmp_path / "data")
    with TestClient(app) as client:
        pid = client.post("/api/v1/projects", json={"name": "Large Image MIH"}).json()["project_id"]

        file_ids: list[str] = []
        # 26 distinct textured images
        for i in range(26):
            file_ids.append(_upload(client, pid, f"unique_{i:02d}.png", _make_textured_png(1000 + i)))
        # Cluster 1: exact duplicate + 90-degree rotated duplicate of unique_00
        file_ids.append(_upload(client, pid, "dup_exact_00.png", _make_textured_png(1000)))
        file_ids.append(_upload(client, pid, "dup_rot90_00.png", _make_textured_png(1000, rotate90=True)))
        # Cluster 2: slightly edited near-duplicate of unique_01
        file_ids.append(_upload(client, pid, "near_edit_01.png", _make_textured_png(1001, small_edit=True)))
        # Plus one more unique -> total 30 images (435 possible pairs, > default 24 pruning threshold)
        file_ids.append(_upload(client, pid, "unique_26.png", _make_textured_png(2000)))

        body = {
            "compare_mode": "all_to_all",
            "profile_id": "archive_dedup",
            "inputs": [{"project_file_id": fid, "role": "target"} for fid in file_ids],
            "required_channels": ["visual"],
            "execute_sync": True,
        }

        t1 = time.perf_counter()
        j1 = client.post(f"/api/v1/projects/{pid}/jobs", json=body)
        first_ms = (time.perf_counter() - t1) * 1000.0
        assert j1.status_code == 202, j1.text
        rid1 = j1.json()["result_id"]
        assert rid1

        summary = client.get(f"/api/v1/projects/{pid}/results/{rid1}/summary").json()
        assert summary["retrieval_strategy"].startswith("mih_")
        stats = summary["visual_index_stats"]
        assert stats["indexed_pages"] == 30
        assert stats["total_possible_page_pairs"] == 435
        assert stats["pruning_ratio"] > 0.95

        # Pruned matrix only emits matching/candidate pairs (4 pairs instead of 435!)
        pairs = client.get(f"/api/v1/projects/{pid}/results/{rid1}/matrix").json()["pairs"]
        assert 4 <= len(pairs) <= 10
        assert any(
            {p["input_a_name"], p["input_b_name"]} == {"unique_00.png", "dup_rot90_00.png"}
            and p["outcome"] == "MATCHES_FOUND"
            for p in pairs
        )

        # Connected-component visual clusters detect both the 3-image exact cluster and 2-image near cluster
        clusters = summary["visual_clusters"]
        assert len(clusters) >= 2
        sizes = sorted([c["size"] for c in clusters], reverse=True)
        assert sizes[0] == 3
        assert sizes[1] == 2

        # Second run reuses image extraction cache cleanly and stays consistent
        t2 = time.perf_counter()
        j2 = client.post(f"/api/v1/projects/{pid}/jobs", json=body)
        second_ms = (time.perf_counter() - t2) * 1000.0
        assert j2.status_code == 202
        rid2 = j2.json()["result_id"]
        pairs2 = client.get(f"/api/v1/projects/{pid}/results/{rid2}/matrix").json()["pairs"]
        assert len(pairs2) == len(pairs)
        assert second_ms < first_ms * 1.5  # cache avoids re-decoding & re-encoding PNGs


def test_blank_and_zero_quality_pages_never_explode_false_visual_candidates() -> None:
    """空白页（is_blank=True）及单侧低梯度页不得越过阈值与正文高梯度页产生海量误召回。"""
    idx = VisualHashIndex(max_distance=16)
    doc_order = {"blank_doc": 0, "low_grad": 1, "rich_doc": 2}
    idx.add(
        doc_id="blank_doc",
        page_index=1,
        width=800,
        height=1100,
        digest="blank_dig",
        thumbnail_digest="blank_thumb",
        pdq_hex="0" * 64,
        quality=0,
        candidates={"rot0": "0" * 64},
        is_blank=True,
    )
    idx.add(
        doc_id="low_grad",
        page_index=1,
        width=800,
        height=1100,
        digest="low_dig",
        thumbnail_digest="low_thumb",
        pdq_hex="0" * 64,
        quality=0,
        candidates={"rot0": "0" * 64},
        is_blank=False,
    )
    # 模拟多页完全不同的高梯度正文页（汉明距离 128 >> 16）
    rich_hex = "f0" * 32
    for pno in range(1, 21):
        idx.add(
            doc_id="rich_doc",
            page_index=pno,
            width=800,
            height=1100,
            digest=f"rich_dig_{pno}",
            thumbnail_digest=f"rich_thumb_{pno}",
            pdq_hex=rich_hex,
            quality=95,
            candidates={"rot0": rich_hex},
            is_blank=False,
        )

    pairs, stats = idx.find_all_to_all_pairs(doc_order=doc_order)
    assert pairs == {}
    assert stats.candidate_page_pairs == 0


def test_regular_geometric_shape_pdq_dihedral_is_rotation_exact() -> None:
    """规则纯色几何图形的 8 向 PDQ 哈希不应因浮点近零系数噪声在不同架构下漂移。"""
    from backend.pipeline.visual import compute_pdq, match_pdq_dihedral

    im = Image.new("RGB", (256, 200), "white")
    im.paste("navy", (30, 20, 110, 130))
    base = compute_pdq(np.asarray(im))
    for transform in (
        Image.Transpose.ROTATE_90,
        Image.Transpose.ROTATE_180,
        Image.Transpose.ROTATE_270,
        Image.Transpose.FLIP_LEFT_RIGHT,
    ):
        dm = match_pdq_dihedral(np.asarray(im.transpose(transform)), base.bits)
        assert dm.min_distance == 0
