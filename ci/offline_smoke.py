"""Standalone zero-network offline smoke test for CI and debian:10-slim (--network none) (§7.5 & A11)."""

from __future__ import annotations

import argparse
import asyncio
import json
import platform
import sqlite3
import sys
import tempfile
from pathlib import Path

from fastapi import FastAPI

from backend.adapters import mineru_adapter as mineru
from backend.adapters.docx_adapter import extract_docx_dual_views
from backend.adapters.ofd_adapter import inspect_ofd_audit
from backend.adapters.pdf_adapter import PdfAdapter
from backend.adapters.pptx_adapter import extract_pptx_presentation
from backend.adapters.xlsx_adapter import extract_xlsx_workbook
from backend.main import create_app
from backend.pipeline.visual import compute_pdq, match_pdq_dihedral
from backend.storage.db import assert_safe_sqlite_version


async def _get(app: FastAPI, path: str) -> tuple[int, bytes]:
    """直接调用 ASGI 应用，使断网验收只依赖生产包。"""
    responses = []

    async def receive():
        return {"type": "http.request", "body": b"", "more_body": False}

    async def send(message):
        responses.append(message)

    await app(
        {"type": "http", "asgi": {"version": "3.0"}, "http_version": "1.1",
         "method": "GET", "scheme": "http", "path": path, "query_string": b"", "headers": []},
        receive, send,
    )
    assert responses[0]["type"] == "http.response.start"
    return responses[0]["status"], b"".join(m["body"] for m in responses[1:])


def _check_mineru(directory: Path) -> None:
    """只依赖运行包，缺少独立环境时明确失败。"""
    import numpy as np
    from PIL import Image, ImageDraw, ImageFont

    runtime = mineru.verify_runtime()
    print(f"[offline-smoke] MinerU {runtime['mineru']} · DocVortex {runtime['docvortex']}")
    image = Image.new("RGB", (360, 220), "white")
    draw = ImageDraw.Draw(image)
    font = ImageFont.load_default()
    for index in range(6):
        draw.text((25, 20 + 30 * index), "Contract amount 123456 USD", fill="black", font=font)
    pixels = np.asarray(image.resize((1440, 880)))
    for tier in ("flash", "basic"):
        (page,) = mineru.parse_document(
            pdf=None, frames={3: pixels}, pages=[3], tier=tier, directory=directory,
            check_active=lambda: None,
        ).pages
        if page["page"] != 3 or not any(
            b["bbox"] and "123456" in "".join(b["text"].split()) for b in page["blocks"]
        ):
            raise AssertionError(f"MinerU {tier} 未能回读合成金额及来源")
        print(f"[offline-smoke] MinerU {tier} OCR OK")


def _check_missing_runtime_diagnostic(tmp: Path) -> None:
    """缺件时必须本地显式报错，不得尝试联网下载 (§7.3 & A11)。"""
    original = mineru.RUNTIME
    try:
        mineru.RUNTIME = tmp / "missing-runtime"
        try:
            mineru.verify_runtime()
        except mineru.MineruUnavailableError:
            print("[offline-smoke] missing-mineru local diagnostic check OK")
        else:
            raise AssertionError("Expected MineruUnavailableError for missing MinerU runtime")
    finally:
        mineru.RUNTIME = original


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--mineru", action="store_true", help="要求本地 MinerU 双档 OCR 通过")
    args = parser.parse_args()
    print(f"[offline-smoke] python={sys.version.split()[0]} arch={platform.machine()} os={platform.system()}")
    sqlite_ver = assert_safe_sqlite_version()
    print(f"[offline-smoke] sqlite3={sqlite_ver} (WAL-reset check OK)")

    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td)
        _check_missing_runtime_diagnostic(tmp)

        # 1. Boot FastAPI app against clean empty temp data dir (no external network, no CDN docs)
        app = create_app(data_dir=tmp / "data", docs_enabled=False)
        status, caps = asyncio.run(_get(app, "/api/v1/capabilities"))
        assert status == 200
        cdata = json.loads(caps)
        assert cdata["formats"]["pdf"]["available"] is True
        assert cdata["formats"]["docx"]["available"] is True
        assert cdata["formats"]["xlsx"]["available"] is True
        assert cdata["formats"]["pptx"]["available"] is True
        assert cdata["formats"]["ofd"]["available"] is True
        if args.mineru:
            _check_mineru(tmp)
            assert cdata["mineru"]["available"] is True
        assert asyncio.run(_get(app, "/docs"))[0] == 404
        status, html = asyncio.run(_get(app, "/"))
        assert status == 200 and b"/assets/" in html

        # 2. Smoke-check PDQ Dihedral
        import numpy as np

        blank_with_box = np.full((256, 256, 3), 255, dtype=np.uint8)
        blank_with_box[40:120, 60:200] = 20
        fp = compute_pdq(blank_with_box)
        rot = np.ascontiguousarray(np.rot90(blank_with_box, 1))
        dm = match_pdq_dihedral(rot, fp.bits)
        assert dm.best_orientation == "rot270" and dm.min_distance <= 4, (
            f"PDQ Dihedral smoke failed: {dm}"
        )

        # 3. Smoke-check XLSX & PPTX parsers on minimal files
        from openpyxl import Workbook
        from pptx import Presentation

        wb = Workbook()
        ws = wb.active
        ws["A1"] = "Item"
        ws["B1"] = "=1+2"  # no cached value -> MUST report UNKNOWN + FORMULA_CACHE_MISSING
        xlsx_p = tmp / "smoke.xlsx"
        wb.save(xlsx_p)
        xres = extract_xlsx_workbook(xlsx_p)
        assert any(g["reason"] == "FORMULA_CACHE_MISSING" for g in xres.gaps)

        prs = Presentation()
        slide = prs.slides.add_slide(prs.slide_layouts[1])
        slide.shapes.title.text = "Offline Smoke Slide"
        pptx_p = tmp / "smoke.pptx"
        prs.save(pptx_p)
        pres = extract_pptx_presentation(pptx_p)
        assert "Offline Smoke Slide" in pres.combined_text

    # Keep references exercised
    _ = (PdfAdapter, extract_docx_dual_views, inspect_ofd_audit, sqlite3.sqlite_version)
    print("[offline-smoke] ALL CHECKS PASSED")


if __name__ == "__main__":
    main()
