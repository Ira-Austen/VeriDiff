"""PDF adapter using pypdfium2: page enumeration, rendering, seal-hidden OCR copies, and independent visibility audit (§3.1 & §3.3)."""

from __future__ import annotations

import ctypes
import hashlib
import json
import math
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

PDF_ADAPTER_VERSION = "pdf_adapter_v2.0"
_ANNOTATION_PIXEL_LIMIT = 40_000_000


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
                ),
                base_chain,
            )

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
