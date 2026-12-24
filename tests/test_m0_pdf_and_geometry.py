"""M0 verification: PDF visibility audit, mixed PDF raster inventory, and geometry (A02/A03)."""

from __future__ import annotations

import math
from pathlib import Path

import numpy as np

from backend.adapters.pdf_adapter import PdfAdapter
from backend.pipeline.geometry import (
    TransformChain,
    codepoint_span_to_utf16,
    make_identity,
    make_rotation,
    make_scale,
    make_translation,
    slice_by_utf16,
)
from tests.fixtures.synthetic_samples import (
    make_mixed_image_amount_pdf,
    make_outlined_vector_text_pdf,
    make_pure_electronic_pdf,
)


def test_reversible_affine_geometry_chain_within_1px_a03() -> None:
    """A03: Known scale + translation + rotation round-trip error must be <= 1 display pixel."""
    t_page = make_identity()
    t_render = make_scale(2.0833333, 2.0833333)  # 150 DPI / 72 pt
    t_roi = make_translation(-120.0, -85.0) @ make_rotation(7.5, cx=500.0, cy=400.0)
    chain = TransformChain(
        display_width=595.0,
        display_height=842.0,
        t_page=t_page,
        t_render=t_render,
        t_roi=t_roi,
    )

    test_pts = [(10.0, 15.0), (297.5, 421.0), (580.25, 810.75)]
    ocr_pts = chain.display_to_ocr(test_pts)
    recovered = chain.ocr_to_display(ocr_pts)

    for (ox, oy), (rx, ry) in zip(test_pts, recovered):
        err = math.hypot(ox - rx, oy - ry)
        assert err < 1e-6, f"Round-trip error too large: {err}"


def test_unicode_codepoint_to_utf16_mapping_with_non_bmp_chars_a03() -> None:
    """A03: Rare CJK Extension B (U+20000) + emoji must map accurately to JS UTF-16 offsets."""
    text = "合同𠀀金额120,000.00元✅确认"
    start = text.index("120,000.00")
    end = start + len("120,000.00")
    u16_start, u16_end = codepoint_span_to_utf16(text, start, end)

    assert u16_start == start + 1
    assert u16_end == end + 1
    assert slice_by_utf16(text, u16_start, u16_end) == "120,000.00"

    rare_start = text.index("𠀀")
    rare_end = rare_start + 1
    ru16_s, ru16_e = codepoint_span_to_utf16(text, rare_start, rare_end)
    assert ru16_e - ru16_s == 2
    assert slice_by_utf16(text, ru16_s, ru16_e) == "𠀀"


def test_pure_electronic_pdf_visibility_audit(tmp_path: Path) -> None:
    """Pure electronic PDF has native text, zero images/annotations, and skips rendering unless visual is requested."""
    pdf_path = make_pure_electronic_pdf(tmp_path / "pure_electronic.pdf")
    with PdfAdapter(pdf_path) as adapter:
        assert adapter.page_count == 1
        report, pixels = adapter.inspect_for_mineru(1, visual_required=False)
        assert pixels is None
        assert report.image_object_count == 0
        assert report.annot_count == 0
        assert report.regions_needing_ocr == []
        assert "120,000.00" in report.native_text

        report_vis, pixels_vis = adapter.inspect_for_mineru(1, visual_required=True)
        assert pixels_vis is not None and pixels_vis.ndim == 3
        assert report_vis.display_width > 0 and report_vis.display_height > 0


def test_mixed_pdf_with_120_chars_flags_image_audit_region(tmp_path: Path) -> None:
    """§9.2 Counterexample #3: >120 native chars still registers raster image region for unmapped-image verification."""
    pdf_a = make_mixed_image_amount_pdf(tmp_path / "mixed_a.pdf", image_amount="120,000.00")
    pdf_b = make_mixed_image_amount_pdf(tmp_path / "mixed_b.pdf", image_amount="130,000.00")

    with PdfAdapter(pdf_a) as adp_a, PdfAdapter(pdf_b) as adp_b:
        rep_a, _ = adp_a.inspect_for_mineru(1)
        rep_b, _ = adp_b.inspect_for_mineru(1)

        alnum_count = sum(ch.isalnum() for ch in rep_a.native_text)
        assert alnum_count >= 120
        assert rep_a.native_text == rep_b.native_text
        assert rep_a.image_object_count == 1
        assert rep_b.image_object_count == 1
        assert len(rep_a.regions_needing_ocr) == 1
        assert rep_a.regions_needing_ocr[0].kind == "image_needs_ocr"

        rend_a = adp_a.render_page(1, dpi=150.0)
        rend_b = adp_b.render_page(1, dpi=150.0)
        diff_pixels = int(np.count_nonzero(np.any(rend_a.image_rgb != rend_b.image_rgb, axis=2)))
        assert diff_pixels > 0


def test_outlined_vector_text_pdf_renders_visible_pixels_for_mineru_audit(tmp_path: Path) -> None:
    """A02: Outlined vector text has empty native text, so inspect_for_mineru renders pixels for coverage check."""
    pdf_path = make_outlined_vector_text_pdf(tmp_path / "outlined_vector.pdf")
    with PdfAdapter(pdf_path) as adapter:
        report, pixels = adapter.inspect_for_mineru(1)
        assert not report.native_text.strip()
        assert report.image_object_count == 0
        assert pixels is not None and pixels.ndim == 3
