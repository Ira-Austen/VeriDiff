"""Local feasibility benchmark: MinerU Flash/Basic, PDQ Dihedral, PDFium visibility audit & DOCX dual views (§4.1 & §9.1)."""

from __future__ import annotations

import json
import platform
import sqlite3
import statistics
import sys
import tempfile
import time
from pathlib import Path

import numpy as np
import pypdfium2

from backend.adapters import mineru_adapter as mineru
from backend.adapters.docx_adapter import extract_docx_dual_views
from backend.adapters.pdf_adapter import PdfAdapter
from backend.pipeline.visual import (
    compute_pdq,
    compute_pixel_diff_count,
    hamming_distance,
    match_pdq_dihedral,
)
from tests.fixtures.synthetic_samples import (
    make_contract_scan_image,
    make_mixed_image_amount_pdf,
    make_pure_electronic_pdf,
    make_tracked_changes_docx,
)


def _median_ms(fn, *, warmup: int = 1, repeats: int = 5) -> tuple[float, list[float], object]:
    last = None
    for _ in range(warmup):
        last = fn()
    runs: list[float] = []
    for _ in range(repeats):
        t0 = time.perf_counter()
        last = fn()
        runs.append(round((time.perf_counter() - t0) * 1000.0, 2))
    return round(statistics.median(runs), 2), runs, last


def main() -> None:
    img_120k = make_contract_scan_image(amount="120,000.00", sign_day="18", permission_word="不得", checked_box=False)
    img_130k = make_contract_scan_image(amount="130,000.00", sign_day="18", permission_word="不得", checked_box=False)
    img_rot90 = np.ascontiguousarray(np.rot90(img_120k, k=1))

    pdq_120 = compute_pdq(img_120k)
    pdq_130 = compute_pdq(img_130k)
    pdq_ms, pdq_runs, _ = _median_ms(lambda: compute_pdq(img_120k), warmup=1, repeats=5)
    dih_ms, dih_runs, dih_match = _median_ms(lambda: match_pdq_dihedral(img_rot90, pdq_120.bits), warmup=1, repeats=5)

    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td)
        pure_pdf = make_pure_electronic_pdf(tmp / "pure.pdf")
        mixed_pdf = make_mixed_image_amount_pdf(tmp / "mixed.pdf", image_amount="120,000.00")
        docx_path = make_tracked_changes_docx(tmp / "rev.docx")

        def _pure_audit():
            with PdfAdapter(pure_pdf) as adp:
                return adp.inspect_for_mineru(1)

        def _mixed_audit():
            with PdfAdapter(mixed_pdf) as adp:
                return adp.inspect_for_mineru(1)

        pure_ms, pure_runs, (pure_rep, _) = _median_ms(_pure_audit, warmup=1, repeats=5)
        mixed_ms, mixed_runs, (mixed_rep, _) = _median_ms(_mixed_audit, warmup=1, repeats=5)
        docx_ms, docx_runs, docx_dual = _median_ms(lambda: extract_docx_dual_views(docx_path), warmup=1, repeats=5)

        mineru_info: dict[str, object] = mineru.capability()
        mineru_timings: dict[str, object] = {}
        if mineru_info.get("available"):
            mineru_info = mineru.verify_runtime()
            for tier in ("flash", "basic"):
                t0 = time.perf_counter()
                (page,) = mineru.parse_document(
                    pdf=None, frames={1: img_120k}, pages=[1], tier=tier, directory=tmp,
                    check_active=lambda: None,
                )
                elapsed = round((time.perf_counter() - t0) * 1000.0, 2)
                text = mineru.physical_text(page)
                mineru_timings[f"mineru_{tier}_single_scan"] = {
                    "elapsed_ms": elapsed,
                    "amount_120k_found": "120,000.00" in text,
                    "blocks": len(page["blocks"]),
                }

    report = {
        "environment": {
            "platform": platform.platform(),
            "machine": platform.machine(),
            "processor": platform.processor(),
            "python": sys.version.split()[0],
            "sqlite_version": sqlite3.sqlite_version,
            "pypdfium2": getattr(pypdfium2, "__version__", "unknown"),
            "mineru": mineru_info,
        },
        "counterexamples": {
            "contract_120k_vs_130k": {
                "pixel_diff": compute_pixel_diff_count(img_120k, img_130k),
                "pdq_hamming": hamming_distance(pdq_120.bits, pdq_130.bits),
            },
            "pdq_dihedral_rot90": {
                "single_orientation_hamming": hamming_distance(compute_pdq(img_rot90).bits, pdq_120.bits),
                "dihedral_min_hamming": dih_match.min_distance,
                "dihedral_best_orientation": dih_match.best_orientation,
                "backend": pdq_120.backend,
            },
            "pdf_visibility_audit": {
                "pure_electronic_image_objects": pure_rep.image_object_count,
                "mixed_pdf_image_objects": mixed_rep.image_object_count,
            },
            "docx_dual_view": {
                "original_p0": docx_dual.original_paragraphs[0].text,
                "accepted_p0": docx_dual.accepted_paragraphs[0].text,
                "original_paragraph_count": len(docx_dual.original_paragraphs),
                "accepted_paragraph_count": len(docx_dual.accepted_paragraphs),
            },
        },
        "timings_ms_median_of_5": {
            "pdf_pure_visibility_audit": {"median_ms": pure_ms, "runs_ms": pure_runs},
            "pdf_mixed_visibility_audit": {"median_ms": mixed_ms, "runs_ms": mixed_runs},
            "pdq_single_256bit": {"median_ms": pdq_ms, "runs_ms": pdq_runs},
            "pdq_dihedral_8way_match": {"median_ms": dih_ms, "runs_ms": dih_runs},
            "docx_dual_view_parse": {"median_ms": docx_ms, "runs_ms": docx_runs},
            **mineru_timings,
        },
    }
    print(json.dumps(report, indent=2, ensure_ascii=False))


if __name__ == "__main__":
    main()
