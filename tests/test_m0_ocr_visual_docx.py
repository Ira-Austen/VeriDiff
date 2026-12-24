"""M0 verification: §9.2 counterexamples (PDQ=0 non-reuse, PDQ Dihedral, mixed PDF MinerU OCR, DOCX dual views)."""

from __future__ import annotations

from pathlib import Path

import numpy as np
import pytest
from docx import Document

from backend.adapters import mineru_adapter as mineru
from backend.adapters.docx_adapter import extract_docx_dual_views
from backend.adapters.pdf_adapter import PdfAdapter
from backend.pipeline.visual import (
    compute_dct64_fallback,
    compute_pdq,
    compute_pixel_diff_count,
    hamming_distance,
    match_pdq_dihedral,
)
from tests.fixtures.synthetic_samples import (
    make_contract_scan_image,
    make_mixed_image_amount_pdf,
    make_tracked_changes_docx,
)


def test_docx_tracked_changes_dual_views_counterexample_9_2(tmp_path: Path) -> None:
    """§9.2 Counterexample #4 + §3.1 paragraph-mark merge and table row revisions."""
    docx_path = make_tracked_changes_docx(tmp_path / "contract_revisions.docx")

    # Confirm the naive python-docx bug cited in §9.2
    naive_doc = Document(str(docx_path))
    assert naive_doc.paragraphs[0].text == "应付金额为元。"

    # Verify our OOXML dual-view adapter recovers exact original & accepted views
    dual = extract_docx_dual_views(docx_path)
    assert dual.has_tracked_changes is True
    assert dual.original_paragraphs[0].text == "应付金额为120000元。"
    assert dual.accepted_paragraphs[0].text == "应付金额为180000元。"

    # Paragraph-mark deletion: separate in original, merged in accepted (§3.1)
    assert dual.original_paragraphs[1].text == "第一段正文，"
    assert dual.original_paragraphs[2].text == "合并后的第二段。"
    assert dual.accepted_paragraphs[1].text == "第一段正文，合并后的第二段。"

    # Table row revisions: old 5% row only in original, new 8% row only in accepted
    assert "旧违约金\t5%" in dual.original_text
    assert "新违约金\t8%" not in dual.original_text
    assert "新违约金\t8%" in dual.accepted_text
    assert "旧违约金\t5%" not in dual.accepted_text


def test_pdq_dihedral_8_way_rotation_recall_and_dct_isolation() -> None:
    """§3.2 & A02: Single-orientation index + 8-way Dihedral query recalls 90/180/270-degree scans."""
    img = make_contract_scan_image(amount="120,000.00")
    indexed = compute_pdq(img)
    assert indexed.bits.shape == (256,)
    assert indexed.quality > 0

    for rot_k, label in ((1, "90"), (2, "180"), (3, "270")):
        rotated = np.ascontiguousarray(np.rot90(img, k=rot_k))
        single_dist = hamming_distance(compute_pdq(rotated).bits, indexed.bits)
        dihedral = match_pdq_dihedral(rotated, indexed.bits)
        assert single_dist > 30, f"Expected single-orientation PDQ to miss {label}-deg rotation, got {single_dist}"
        assert dihedral.min_distance <= 4, f"Expected Dihedral to recall {label}-deg rotation, got {dihedral}"

    mirrored = np.ascontiguousarray(np.fliplr(img))
    assert match_pdq_dihedral(mirrored, indexed.bits).min_distance <= 4

    algo_id, dct_bits = compute_dct64_fallback(img)
    assert algo_id == "dct64_v1"
    assert dct_bits.shape == (64,)


def test_pdq_zero_amount_change_counterexample_and_mineru_reading(tmp_path: Path) -> None:
    """§9.2 Counterexample #1: PDQ distance <= 4 (often 0) on 120k vs 130k, so MinerU must read each independently."""
    img_120k = make_contract_scan_image(amount="120,000.00")
    img_130k = make_contract_scan_image(amount="130,000.00")

    pix_diff = compute_pixel_diff_count(img_120k, img_130k)
    pdq_dist = hamming_distance(compute_pdq(img_120k).bits, compute_pdq(img_130k).bits)
    assert pix_diff > 0
    assert pdq_dist <= 4

    if not (mineru.RUNTIME / "mineru-env").is_dir():
        pytest.skip("未部署可选的本地 MinerU 环境")

    (page_a,) = mineru.parse_document(
        pdf=None, frames={1: img_120k}, pages=[1], tier="basic", directory=tmp_path, check_active=lambda: None
    ).pages
    (page_b,) = mineru.parse_document(
        pdf=None, frames={1: img_130k}, pages=[1], tier="basic", directory=tmp_path, check_active=lambda: None
    ).pages
    assert "120,000.00" in mineru.physical_text(page_a)
    assert "130,000.00" in mineru.physical_text(page_b)


def test_mixed_pdf_image_region_audit_and_mineru_end_to_end(tmp_path: Path) -> None:
    """§9.2 Counterexample #3: mixed PDF flags raster image region and MinerU reads distinct embedded amounts."""
    pdf_a = make_mixed_image_amount_pdf(tmp_path / "m_a.pdf", image_amount="120,000.00")
    pdf_b = make_mixed_image_amount_pdf(tmp_path / "m_b.pdf", image_amount="130,000.00")

    for pdf_path in (pdf_a, pdf_b):
        with PdfAdapter(pdf_path) as adapter:
            rep, _ = adapter.inspect_for_mineru(1)
            assert rep.image_object_count == 1
            assert len(rep.regions_needing_ocr) == 1
            assert rep.regions_needing_ocr[0].kind == "image_needs_ocr"

    if not (mineru.RUNTIME / "mineru-env").is_dir():
        pytest.skip("未部署可选的本地 MinerU 环境")

    texts: list[str] = []
    for pdf_path in (pdf_a, pdf_b):
        (page,) = mineru.parse_document(
            pdf=pdf_path, frames={}, pages=[1], tier="basic", directory=tmp_path, check_active=lambda: None
        ).pages
        texts.append(mineru.physical_text(page))

    assert "120,000.00" in texts[0]
    assert "130,000.00" in texts[1]
