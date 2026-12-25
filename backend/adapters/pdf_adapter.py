"""PDF adapter using pypdfium2: page enumeration, rendering, seal-hidden OCR copies, and independent visibility audit (§3.1 & §3.3)."""

from __future__ import annotations

import ctypes
import hashlib
import json
import math
import re
from contextlib import closing
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Self

import numpy as np
import pypdfium2 as pdfium
import pypdfium2.raw as pdfium_c
from PIL import Image

from backend.pipeline.geometry import (
    TransformChain,
    make_identity,
    make_pdf_page_to_display,
    make_scale,
    polygon_bounds,
)

PDF_ADAPTER_VERSION = "pdf_adapter_v2.1"
_ANNOTATION_PIXEL_LIMIT = 40_000_000
_PAGE_NUMBER_LINE_RE = re.compile(
    r"^(?:[-—–·\s]*\d{1,5}[-—–·\s]*|第\s*\d{1,5}\s*页(?:\s*[/／共]\s*第?\s*\d{1,5}\s*页?)?|"
    r"Page\s+\d{1,5}(?:\s*(?:of|/)\s*\d{1,5})?)$",
    re.IGNORECASE,
)


@dataclass
class PageRegion:
    """Audit region on a PDF page in display-plane coordinates."""

    region_id: str
    kind: str  # "native_text" | "image_needs_ocr"
    bbox_display: tuple[float, float, float, float]
    needs_ocr: bool
    reason: str
    metadata: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "region_id": self.region_id,
            "kind": self.kind,
            "bbox_display": list(self.bbox_display),
            "needs_ocr": self.needs_ocr,
            "reason": self.reason,
            "metadata": self.metadata,
        }


@dataclass(frozen=True)
class PdfAnnotation:
    """只留类别和归一化原页矩形，不读取批注正文、链接目标或签名值。"""

    kind: str
    bbox: tuple[float, float, float, float] | None


@dataclass
class PageVisibilityReport:
    """Independent PDFium visibility & annotation audit report paired with MinerU extraction (§3.3)."""

    page_index: int  # 1-based
    display_width: float
    display_height: float
    native_text: str
    image_object_count: int
    annot_count: int
    invisible_text_objects: int
    garbled_char_count: int
    regions: list[PageRegion]
    path_object_count: int = 0
    annotations: list[PdfAnnotation] = field(default_factory=list)
    annotation_pixels_changed: bool | None = None
    has_unverified_link: bool = False
    annotation_review_keys: tuple[str, str] | None = None

    @property
    def regions_needing_ocr(self) -> list[PageRegion]:
        return [r for r in self.regions if r.needs_ocr]


@dataclass
class RenderedPage:
    page_index: int  # 1-based
    dpi: float
    image_rgb: np.ndarray  # H x W x 3 uint8 RGB
    transforms: TransformChain


def _is_garbled_char(ch: str) -> bool:
    code = ord(ch)
    if ch == "\ufffd":
        return True
    if 0xE000 <= code <= 0xF8FF:  # Private Use Area (often broken ToUnicode CMap)
        return True
    return bool(code < 32 and ch not in ("\n", "\r", "\t"))


def _is_text_object_invisible(raw_obj: object) -> bool:
    render_mode = int(pdfium_c.FPDFTextObj_GetTextRenderMode(raw_obj))
    if render_mode == pdfium_c.FPDF_TEXTRENDERMODE_INVISIBLE:
        return True
    r, g, b, a = ctypes.c_uint(), ctypes.c_uint(), ctypes.c_uint(), ctypes.c_uint()
    ok = pdfium_c.FPDFPageObj_GetFillColor(
        raw_obj, ctypes.byref(r), ctypes.byref(g), ctypes.byref(b), ctypes.byref(a)
    )
    if ok:
        if a.value == 0:
            return True
        if (
            r.value >= 252
            and g.value >= 252
            and b.value >= 252
            and render_mode == pdfium_c.FPDF_TEXTRENDERMODE_FILL
        ):
            return True
    return False


def _annotation_kind(annot: object) -> str:
    subtype = pdfium_c.FPDFAnnot_GetSubtype(annot)
    if pdfium_c.FPDFAnnot_HasKey(annot, b"FT"):
        # 有些签名使用非标准的批注子类型。只核对直接声明的 /FT /Sig。
        value = (pdfium_c.FPDF_WCHAR * 4)()
        size = pdfium_c.FPDFAnnot_GetStringValue(annot, b"FT", value, ctypes.sizeof(value))
        if size == 8 and bytes(value) == "Sig\0".encode("utf-16-le"):
            return "signature"
        return "form"
    if subtype in (pdfium_c.FPDF_ANNOT_WIDGET, pdfium_c.FPDF_ANNOT_XFAWIDGET):
        return "form"
    if subtype == pdfium_c.FPDF_ANNOT_STAMP:
        return "stamp"
    if subtype != pdfium_c.FPDF_ANNOT_LINK:
        return "annotation"
    # 带外观流或附文的链接也可能包含正文。
    keys = (b"AP", b"Contents", b"RC", b"Popup", b"Parent", b"AA")
    if any(pdfium_c.FPDFAnnot_HasKey(annot, key) for key in keys):
        return "annotation"
    return "link"


def _is_borderless_navigation(annot: object) -> bool:
    # PDFium 可能不绘制链接边框。/BS 可以覆盖 /Border，无法读取宽度时保留待核。
    if pdfium_c.FPDFAnnot_HasKey(annot, b"BS"):
        return False
    if not any(pdfium_c.FPDFAnnot_HasKey(annot, key) for key in (b"A", b"Dest")):
        return False
    x, y, width = ctypes.c_float(), ctypes.c_float(), ctypes.c_float()
    return bool(pdfium_c.FPDFAnnot_GetBorder(annot, x, y, width)) and width.value == 0


def _annotation_box(
    annot: object, chain: TransformChain
) -> tuple[float, float, float, float] | None:
    rect = pdfium_c.FS_RECTF()
    if not pdfium_c.FPDFAnnot_GetRect(annot, rect):
        return None
    # 部分签章的上下边颠倒。先转到原页显示平面，再取外包框并裁到可见范围。
    points = chain.page_to_display([(rect.left, rect.bottom), (rect.right, rect.top)])
    bounds = polygon_bounds(chain.normalize_display_points(points))
    if not all(map(math.isfinite, bounds)):
        return None
    x, y, right, bottom = bounds
    box = max(x, 0.0), max(y, 0.0), min(right, 1.0), min(bottom, 1.0)
    return box if box[0] < box[2] and box[1] < box[3] else None


def _inspect_annotations(
    page: pdfium.PdfPage, report: PageVisibilityReport, chain: TransformChain
) -> None:
    for index in range(report.annot_count):
        annot = pdfium_c.FPDFPage_GetAnnot(page, index)
        if not annot:
            report.annotations.append(PdfAnnotation("unknown", None))
            continue
        try:
            kind = _annotation_kind(annot)
            box = _annotation_box(annot, chain)
            if kind == "link" and (not box or not _is_borderless_navigation(annot)):
                report.has_unverified_link = True
            report.annotations.append(PdfAnnotation(kind, box))
        finally:
            pdfium_c.FPDFPage_CloseAnnot(annot)


def _annotation_review_keys(
    report: PageVisibilityReport, pixels: np.ndarray, plain: np.ndarray
) -> tuple[str, str] | None:
    """只比较同一物理页上全部批注的组合效果，摘要仅用于本地排序。"""
    if len(report.annotations) != report.annot_count or any(
        a.kind not in {"signature", "stamp", "annotation"} or a.bbox is None
        for a in report.annotations
    ):
        return None
    height, width = pixels.shape[:2]
    boxes = sorted((a.kind, a.bbox) for a in report.annotations)
    layout = (report.display_width, report.display_height, width, height, boxes)
    digest = hashlib.sha256(json.dumps(layout, allow_nan=False).encode("utf-8"))
    layout_key = digest.hexdigest()
    outside = pixels != plain
    budget = _ANNOTATION_PIXEL_LIMIT
    for _, (left, top, right, bottom) in boxes:
        # 为栅格化边缘留一像素。限制重叠大框的累计工作量。
        x = max(0, math.floor(left * width) - 1)
        y = max(0, math.floor(top * height) - 1)
        end_x = min(width, math.ceil(right * width) + 1)
        end_y = min(height, math.ceil(bottom * height) + 1)
        budget -= (end_x - x) * (end_y - y)
        if budget < 0:
            return None
        marked = pixels[y:end_y, x:end_x]
        underlying = plain[y:end_y, x:end_x]
        if np.array_equal(marked, underlying):
            return None
        digest.update(np.ascontiguousarray(marked))
        digest.update(np.ascontiguousarray(underlying))
        outside[y:end_y, x:end_x] = False
    if outside.any():
        return None
    return layout_key, digest.hexdigest()


class PdfAdapter:
    """In-process serial PDFium document adapter (§2.1 & §3.1)."""

    def __init__(self, pdf_path: Path | str) -> None:
        self.pdf_path = Path(pdf_path)
        self._doc = pdfium.PdfDocument(str(self.pdf_path))

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *args: object) -> None:
        self.close()

    def close(self) -> None:
        if self._doc is not None:
            self._doc.close()
            self._doc = None

    @property
    def page_count(self) -> int:
        return len(self._doc)

    def seal_annotations(self, page_index: int, *, hidden: bool = False) -> list[int]:
        """仅选择显式签名和图章，保留表单、普通批注和类型不明的外观。"""
        indexes = []
        with closing(self._doc[page_index - 1]) as page:
            for index in range(pdfium_c.FPDFPage_GetAnnotCount(page)):
                annot = pdfium_c.FPDFPage_GetAnnot(page, index)
                if not annot:
                    continue
                try:
                    if _annotation_kind(annot) not in {"stamp", "signature"}:
                        continue
                    flags = pdfium_c.FPDFAnnot_GetFlags(annot)
                    if flags < 0 or flags & pdfium_c.FPDF_ANNOT_FLAG_NOVIEW:
                        continue
                    if bool(flags & pdfium_c.FPDF_ANNOT_FLAG_HIDDEN) == hidden:
                        indexes.append(index)
                finally:
                    pdfium_c.FPDFPage_CloseAnnot(annot)
        return indexes

    def hide_seal_annotations(self, page_index: int, indexes: list[int]) -> None:
        """只对独立打开的识别副本设置隐藏标志，不删除对象或修改其他标志。"""
        with closing(self._doc[page_index - 1]) as page:
            for index in indexes:
                annot = pdfium_c.FPDFPage_GetAnnot(page, index)
                if not annot:
                    raise ValueError("无法定位签章批注")
                try:
                    flags = pdfium_c.FPDFAnnot_GetFlags(annot)
                    if flags < 0 or _annotation_kind(annot) not in {"stamp", "signature"}:
                        raise ValueError("签章批注与原页不一致")
                    if not pdfium_c.FPDFAnnot_SetFlags(
                        annot, flags | pdfium_c.FPDF_ANNOT_FLAG_HIDDEN
                    ):
                        raise ValueError("无法隐藏识别副本中的签章批注")
                finally:
                    pdfium_c.FPDFPage_CloseAnnot(annot)

    def save_ocr_copy(self, target: Path) -> None:
        """只允许在任务临时目录创建新副本，禁止覆盖输入文件。"""
        with target.open("xb") as stream:
            self._doc.save(stream)

    def _audit_page(self, page_index: int) -> tuple[PageVisibilityReport, TransformChain]:
        """Audit native text, raster images, annotations, invisible text, and garbled chars."""
        if page_index < 1 or page_index > len(self._doc):
            raise IndexError(f"Page {page_index} out of range 1..{len(self._doc)}")

        with closing(self._doc[page_index - 1]) as page:
            cropbox = page.get_bbox()
            rotation = page.get_rotation()
            t_page, disp_w, disp_h = make_pdf_page_to_display(cropbox, rotation)
            base_chain = TransformChain(
                display_width=disp_w,
                display_height=disp_h,
                t_page=t_page,
                t_render=make_identity(),
                t_roi=make_identity(),
            )

            with closing(page.get_textpage()) as textpage:
                native_text = textpage.get_text_bounded() or ""

            annot_count = int(pdfium_c.FPDFPage_GetAnnotCount(page))
            image_boxes_display: list[tuple[float, float, float, float]] = []
            invisible_text_count = 0
            path_object_count = 0

            for obj in page.get_objects(max_depth=8):
                obj_type = obj.type
                if obj_type == pdfium_c.FPDF_PAGEOBJ_TEXT:
                    if _is_text_object_invisible(obj.raw):
                        invisible_text_count += 1
                elif obj_type == pdfium_c.FPDF_PAGEOBJ_IMAGE:
                    try:
                        left, bottom, right, top = obj.get_bounds()
                        disp_pts = base_chain.page_to_display(
                            [(left, bottom), (right, bottom), (right, top), (left, top)]
                        )
                        disp_bbox = polygon_bounds(disp_pts)
                    except (pdfium.PdfiumError, RuntimeError, ValueError, ZeroDivisionError):
                        disp_bbox = (0.0, 0.0, disp_w, disp_h)
                    image_boxes_display.append(disp_bbox)
                elif obj_type == pdfium_c.FPDF_PAGEOBJ_PATH:
                    path_object_count += 1

            garbled_count = sum(1 for ch in native_text if _is_garbled_char(ch))
            regions: list[PageRegion] = []
            if native_text.strip():
                regions.append(
                    PageRegion(
                        region_id=f"p{page_index}_native",
                        kind="native_text",
                        bbox_display=(0.0, 0.0, disp_w, disp_h),
                        needs_ocr=False,
                        reason="NATIVE_TEXT_LAYER",
                        metadata={"char_count": len(native_text)},
                    )
                )
            for idx, bbox in enumerate(image_boxes_display, start=1):
                regions.append(
                    PageRegion(
                        region_id=f"p{page_index}_img_{idx}",
                        kind="image_needs_ocr",
                        bbox_display=bbox,
                        needs_ocr=True,
                        reason="UNCOVERED_RASTER_IMAGE",
                    )
                )

            return (
                PageVisibilityReport(
                    page_index=page_index,
                    display_width=disp_w,
                    display_height=disp_h,
                    native_text=native_text,
                    image_object_count=len(image_boxes_display),
                    annot_count=annot_count,
                    invisible_text_objects=invisible_text_count,
                    garbled_char_count=garbled_count,
                    regions=regions,
                    path_object_count=path_object_count,
                ),
                base_chain,
            )

    def extract_native_fast_path_page(
        self,
        page_index: int,
        *,
        min_chars: int = 20,
        max_paths: int = 15,
    ) -> dict[str, Any] | None:
        """对纯原生可选中正文页（无图、无批注、无矢量表格、无乱码/隐藏字）直接用 PDFium 提取物理区块。

        不满足严格纯净条件时返回 None，交由 MinerU 完整版面与 OCR 流水线处理。
        """
        report, chain = self._audit_page(page_index)
        compact_native = "".join(report.native_text.split())
        if (
            len(compact_native) < min_chars
            or report.image_object_count > 0
            or report.garbled_char_count > 0
            or report.invisible_text_objects > 0
            or report.annot_count > 0
            or report.path_object_count >= max_paths
        ):
            return None

        spans: list[tuple[float, float, float, float, str]] = []
        with closing(self._doc[page_index - 1]) as page, closing(page.get_textpage()) as textpage:
            rect_count = int(textpage.count_rects())
            for idx in range(rect_count):
                left, bottom, right, top = textpage.get_rect(idx)
                seg = (textpage.get_text_bounded(left, bottom, right, top) or "").strip()
                if not seg:
                    continue
                disp_pts = chain.page_to_display(
                    [(left, bottom), (right, bottom), (right, top), (left, top)]
                )
                x0, y0, x1, y1 = polygon_bounds(chain.normalize_display_points(disp_pts))
                box = (
                    max(0.0, min(1.0, x0)),
                    max(0.0, min(1.0, y0)),
                    max(0.0, min(1.0, x1)),
                    max(0.0, min(1.0, y1)),
                )
                if box[0] < box[2] and box[1] < box[3]:
                    spans.append((box[0], box[1], box[2], box[3], seg))

        if not spans:
            return None

        # 按视觉行合并同一水平基线上的文字矩形，保持自然阅读顺序。
        spans.sort(key=lambda item: (round(item[1], 3), item[0]))
        lines: list[dict[str, Any]] = []
        for x0, y0, x1, y1, seg in spans:
            if lines:
                prev = lines[-1]
                prev_mid = (prev["y0"] + prev["y1"]) * 0.5
                curr_mid = (y0 + y1) * 0.5
                line_h = max(prev["y1"] - prev["y0"], y1 - y0, 0.01)
                if abs(curr_mid - prev_mid) <= line_h * 0.65:
                    prev["parts"].append((x0, seg))
                    prev["x0"] = min(prev["x0"], x0)
                    prev["y0"] = min(prev["y0"], y0)
                    prev["x1"] = max(prev["x1"], x1)
                    prev["y1"] = max(prev["y1"], y1)
                    continue
            lines.append({"x0": x0, "y0": y0, "x1": x1, "y1": y1, "parts": [(x0, seg)]})

        line_items: list[tuple[str, list[float], str]] = []
        for ln in lines:
            ln["parts"].sort(key=lambda p: p[0])
            text_line = "".join(p[1] for p in ln["parts"]).strip()
            if not text_line:
                continue
            bbox = [round(ln["x0"], 4), round(ln["y0"], 4), round(ln["x1"], 4), round(ln["y1"], 4)]
            kind = "text"
            if (ln["y1"] <= 0.08 or ln["y0"] >= 0.92) and len(text_line) <= 60:
                if _PAGE_NUMBER_LINE_RE.match(text_line):
                    kind = "page_number"
                elif ln["y1"] <= 0.08:
                    kind = "header"
                else:
                    kind = "footer"
            line_items.append((kind, bbox, text_line))

        # 合并连续正文行为段落块，避免单行过碎，同时保证每个块都有真实边界框。
        blocks: list[dict[str, Any]] = []
        for kind, bbox, text_line in line_items:
            if kind == "text" and blocks and blocks[-1]["type"] == "text":
                prev_b = blocks[-1]["bbox"]
                line_h = max(bbox[3] - bbox[1], 0.012)
                if bbox[1] - prev_b[3] <= line_h * 1.4 and len(blocks[-1]["text"]) < 1200:
                    blocks[-1]["text"] += "\n" + text_line
                    blocks[-1]["bbox"] = [
                        min(prev_b[0], bbox[0]),
                        min(prev_b[1], bbox[1]),
                        max(prev_b[2], bbox[2]),
                        max(prev_b[3], bbox[3]),
                    ]
                    continue
            blocks.append(
                {
                    "index": len(blocks),
                    "path": [],
                    "type": kind,
                    "root": kind,
                    "bbox": bbox,
                    "continues_prev": False,
                    "text": text_line,
                }
            )

        extracted_compact = "".join("".join(b["text"].split()) for b in blocks)
        if len(extracted_compact) < len(compact_native) * 0.88:
            # 若矩形提取与全文存在显著差异，宁可回退 MinerU 也不冒险遗漏。
            return None

        return {
            "page": page_index,
            "blocks": blocks,
            "display_width": report.display_width,
            "display_height": report.display_height,
            "native_fast_path": True,
        }

    def inspect_for_mineru(
        self, page_index: int, *, visual_required: bool = False
    ) -> tuple[PageVisibilityReport, np.ndarray | None]:
        """独立核查 PDF 可见性、批注位置与开关批注像素差异。"""
        report, chain = self._audit_page(page_index)
        pixels = None
        if visual_required or not report.native_text.strip():
            pixels = self.render_page(page_index).image_rgb
        if report.annot_count <= 0:
            return report, pixels

        # PDFium 绘制便签时可能调整图标矩形，先渲染再读取位置。超大页跳过额外对照。
        scale = 150 / 72
        size = math.ceil(chain.display_width * scale) * math.ceil(chain.display_height * scale)
        plain = None
        if size <= _ANNOTATION_PIXEL_LIMIT:
            try:
                if pixels is None:
                    pixels = self.render_page(page_index).image_rgb
                plain = self.render_page(page_index, draw_annots=False).image_rgb
                if pixels.shape == plain.shape:
                    report.annotation_pixels_changed = not np.array_equal(pixels, plain)
            except (pdfium.PdfiumError, ValueError, RuntimeError, OverflowError, MemoryError):
                # 额外对照不可用时保留待核，不能影响必需的原页渲染。
                report.annotation_pixels_changed = None
        with closing(self._doc[page_index - 1]) as page:
            _inspect_annotations(page, report, chain)
        if report.annotation_pixels_changed and pixels is not None and plain is not None:
            try:
                report.annotation_review_keys = _annotation_review_keys(report, pixels, plain)
            except (ValueError, OverflowError, MemoryError):
                # 归组失败仍保留已有的整页对照和逐页待核记录。
                report.annotation_review_keys = None
        return report, pixels

    def render_page(
        self, page_index: int, *, dpi: float = 150.0, draw_annots: bool = True
    ) -> RenderedPage:
        """Render 1-based PDF page to RGB ndarray with exact T_page and T_render."""
        if page_index < 1 or page_index > len(self._doc):
            raise IndexError(f"Page {page_index} out of range 1..{len(self._doc)}")
        scale = dpi / 72.0
        with closing(self._doc[page_index - 1]) as page:
            cropbox = page.get_bbox()
            rotation = page.get_rotation()
            t_page, disp_w, disp_h = make_pdf_page_to_display(cropbox, rotation)
            bitmap = page.render(scale=scale, draw_annots=draw_annots)
            try:
                pil_img: Image.Image = bitmap.to_pil().convert("RGB")
            finally:
                bitmap.close()
            arr = np.asarray(pil_img, dtype=np.uint8)
            img_h, img_w = arr.shape[:2]
            sx = img_w / disp_w if disp_w > 0 else scale
            sy = img_h / disp_h if disp_h > 0 else scale
            chain = TransformChain(
                display_width=disp_w,
                display_height=disp_h,
                t_page=t_page,
                t_render=make_scale(sx, sy),
                t_roi=make_identity(),
            )
            return RenderedPage(page_index=page_index, dpi=dpi, image_rgb=arr, transforms=chain)
