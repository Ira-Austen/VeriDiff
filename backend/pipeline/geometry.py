"""Homogeneous coordinate transform chains and Unicode/UTF-16 span mapping (§3.1 & A03)."""

from __future__ import annotations

import math
import re
from bisect import bisect_left
from collections.abc import Iterable
from dataclasses import dataclass

import numpy as np


def make_identity() -> np.ndarray:
    return np.eye(3, dtype=np.float64)


def make_translation(tx: float, ty: float) -> np.ndarray:
    return np.array([[1.0, 0.0, tx], [0.0, 1.0, ty], [0.0, 0.0, 1.0]], dtype=np.float64)


def make_scale(sx: float, sy: float) -> np.ndarray:
    return np.array([[sx, 0.0, 0.0], [0.0, sy, 0.0], [0.0, 0.0, 1.0]], dtype=np.float64)


def make_rotation(degrees_cw: float, cx: float = 0.0, cy: float = 0.0) -> np.ndarray:
    """Clockwise rotation around (cx, cy) in top-left Y-down display coordinates."""
    rad = math.radians(degrees_cw)
    c, s = math.cos(rad), math.sin(rad)
    rot = np.array([[c, -s, 0.0], [s, c, 0.0], [0.0, 0.0, 1.0]], dtype=np.float64)
    return make_translation(cx, cy) @ rot @ make_translation(-cx, -cy)


def make_pdf_page_to_display(
    cropbox: tuple[float, float, float, float], rotation_deg: int = 0
) -> tuple[np.ndarray, float, float]:
    """Build T_page mapping PDF bottom-left Y-up coords to top-left Y-down display plane.

    Returns (T_page, display_width, display_height) in PDF points.
    """
    left, bottom, right, top = cropbox
    w = right - left
    h = top - bottom
    rot = rotation_deg % 360

    # Shift cropbox origin to (0,0) and flip Y (top -> 0, bottom -> h)
    t_base = np.array(
        [
            [1.0, 0.0, -left],
            [0.0, -1.0, top],
            [0.0, 0.0, 1.0],
        ],
        dtype=np.float64,
    )

    if rot == 0:
        return t_base, w, h
    if rot == 90:
        # 90 deg clockwise: (x, y) in [0,w]x[0,h] -> (h - y, x) in [0,h]x[0,w]
        t_rot = np.array([[0.0, -1.0, h], [1.0, 0.0, 0.0], [0.0, 0.0, 1.0]], dtype=np.float64)
        return t_rot @ t_base, h, w
    if rot == 180:
        t_rot = np.array([[-1.0, 0.0, w], [0.0, -1.0, h], [0.0, 0.0, 1.0]], dtype=np.float64)
        return t_rot @ t_base, w, h
    if rot == 270:
        t_rot = np.array([[0.0, 1.0, 0.0], [-1.0, 0.0, w], [0.0, 0.0, 1.0]], dtype=np.float64)
        return t_rot @ t_base, h, w
    raise ValueError(f"Unsupported PDF page rotation: {rotation_deg}")


def apply_homography(matrix: np.ndarray, points: Iterable[tuple[float, float]]) -> list[tuple[float, float]]:
    """Apply 3x3 homogeneous column-vector transform with perspective division (§3.1)."""
    pts = list(points)
    if not pts:
        return []
    arr = np.array([[x, y, 1.0] for x, y in pts], dtype=np.float64).T  # (3, N)
    transformed = matrix @ arr
    w = transformed[2, :]
    if np.any(np.abs(w) < 1e-12):
        raise ZeroDivisionError("Degenerate homogeneous coordinate w ~= 0 during perspective division")
    xs = transformed[0, :] / w
    ys = transformed[1, :] / w
    return [(float(x), float(y)) for x, y in zip(xs, ys)]


def bbox_to_polygon(x0: float, y0: float, x1: float, y1: float) -> list[tuple[float, float]]:
    return [(x0, y0), (x1, y0), (x1, y1), (x0, y1)]


def polygon_bounds(poly: Iterable[tuple[float, float]]) -> tuple[float, float, float, float]:
    pts = list(poly)
    xs = [p[0] for p in pts]
    ys = [p[1] for p in pts]
    return min(xs), min(ys), max(xs), max(ys)


@dataclass(frozen=True)
class TransformChain:
    """Full reversible coordinate chain from original file -> display -> render -> OCR ROI (§3.1)."""

    display_width: float
    display_height: float
    t_page: np.ndarray
    t_render: np.ndarray
    t_roi: np.ndarray

    def page_to_display(self, points: Iterable[tuple[float, float]]) -> list[tuple[float, float]]:
        return apply_homography(self.t_page, points)

    def display_to_render(self, points: Iterable[tuple[float, float]]) -> list[tuple[float, float]]:
        return apply_homography(self.t_render, points)

    def display_to_ocr(self, points: Iterable[tuple[float, float]]) -> list[tuple[float, float]]:
        return apply_homography(self.t_roi @ self.t_render, points)

    def ocr_to_display(self, points: Iterable[tuple[float, float]]) -> list[tuple[float, float]]:
        """OCR box back to display plane = inverse(T_roi x T_render) x OCR_vertices (§3.1)."""
        inv = np.linalg.inv(self.t_roi @ self.t_render)
        return apply_homography(inv, points)

    def normalize_display_points(
        self, points: Iterable[tuple[float, float]]
    ) -> list[tuple[float, float]]:
        if self.display_width <= 0 or self.display_height <= 0:
            raise ValueError("Invalid display dimensions for normalization")
        return [(x / self.display_width, y / self.display_height) for x, y in points]

    def to_serializable(self) -> dict[str, object]:
        return {
            "display_width": self.display_width,
            "display_height": self.display_height,
            "t_page": self.t_page.tolist(),
            "t_render": self.t_render.tolist(),
            "t_roi": self.t_roi.tolist(),
        }

    @classmethod
    def from_serializable(cls, data: dict[str, object]) -> TransformChain:
        return cls(
            display_width=float(data["display_width"]),  # type: ignore[arg-type]
            display_height=float(data["display_height"]),  # type: ignore[arg-type]
            t_page=np.array(data["t_page"], dtype=np.float64),
            t_render=np.array(data["t_render"], dtype=np.float64),
            t_roi=np.array(data["t_roi"], dtype=np.float64),
        )


def layout_text_with_offsets(text: str) -> tuple[str, list[int]]:
    """忽略版式空白，保留独立数字、英文单词之间的边界。"""
    chars: list[str] = []
    offsets: list[int] = []
    for i, ch in enumerate(text):
        if ch.isspace():
            continue
        if offsets and offsets[-1] + 1 < i:
            last = chars[-1]
            if (last.isdecimal() and ch.isdecimal()) or (
                last.isascii() and last.isalnum() and ch.isascii() and ch.isalnum()
            ):
                chars.append(" ")
                offsets.append(offsets[-1] + 1)
        chars.append(ch)
        offsets.append(i)
    return "".join(chars), offsets


def build_codepoint_to_utf16_table(text: str) -> list[int]:
    """Return array of length len(text) + 1 mapping Unicode code-point index -> UTF-16 code unit offset."""
    offsets = [0] * (len(text) + 1)
    u16 = 0
    for idx, ch in enumerate(text):
        offsets[idx] = u16
        u16 += 2 if ord(ch) > 0xFFFF else 1
    offsets[len(text)] = u16
    return offsets


class Utf16Index:
    """只记录占两个 UTF-16 码元的字符位置，按文档复用，不保留原文。"""

    def __init__(self, text: str) -> None:
        self.length = len(text)
        self.extra = tuple(m.start() for m in re.finditer(r"[\U00010000-\U0010ffff]", text))

    def span(self, start: int, end: int) -> tuple[int, int]:
        if start < 0 or end < start or end > self.length:
            raise IndexError(f"Span [{start}, {end}) out of bounds for text length {self.length}")
        return start + bisect_left(self.extra, start), end + bisect_left(self.extra, end)


def codepoint_span_to_utf16(text: str, start: int, end: int) -> tuple[int, int]:
    """Convert half-open Unicode code-point span [start, end) to browser UTF-16 [utf16_start, utf16_end)."""
    return Utf16Index(text).span(start, end)


def slice_by_utf16(text: str, utf16_start: int, utf16_end: int) -> str:
    """Simulate JavaScript String.prototype.slice(utf16_start, utf16_end) for verification (A03)."""
    raw = text.encode("utf-16-le")
    return raw[utf16_start * 2 : utf16_end * 2].decode("utf-16-le")
