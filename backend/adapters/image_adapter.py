"""Image & multi-page TIFF adapter (JPG, PNG, WebP, TIFF) preserving color and orientation (§3.1)."""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import numpy as np
from PIL import Image, ImageOps, UnidentifiedImageError

from backend.pipeline.geometry import TransformChain, make_identity

IMAGE_ADAPTER_VERSION = "image_adapter_v1.0"
SUPPORTED_IMAGE_EXTENSIONS = {".jpg", ".jpeg", ".png", ".webp", ".tif", ".tiff"}


@dataclass
class ImageFrameUnit:
    frame_index: int  # 1-based
    original_width: int
    original_height: int
    exif_orientation: int
    image_rgb: np.ndarray | None
    transforms: TransformChain | None
    status: str  # "CHECKED" | "NEEDS_REVIEW" | "FAILED"
    gap_reason: str | None = None
    metadata: dict[str, Any] = field(default_factory=dict)


@dataclass
class ImageDocumentResult:
    format_name: str
    frame_count: int
    frames: list[ImageFrameUnit]
    gaps: list[dict[str, Any]] = field(default_factory=list)


def load_image_frames(
    path: Path | str, *, max_frame_pixels: int = 40_000_000
) -> ImageDocumentResult:
    """Enumerate and decode all frames of an image or multi-page TIFF without dropping bad frames (§3.1)."""
    file_path = Path(path)
    frames: list[ImageFrameUnit] = []
    gaps: list[dict[str, Any]] = []

    try:
        with Image.open(file_path) as im:
            fmt = (im.format or file_path.suffix.lstrip(".")).upper()
            n_frames = int(getattr(im, "n_frames", 1))
            for idx in range(n_frames):
                frame_no = idx + 1
                try:
                    im.seek(idx)
                    exif = im.getexif()
                    orientation = int(exif.get(274, 1)) if exif else 1
                    w, h = im.size
                    if w * h > max_frame_pixels:
                        reason = f"FRAME_EXCEEDS_MAX_PIXELS({w}x{h}>{max_frame_pixels})"
                        frames.append(
                            ImageFrameUnit(
                                frame_index=frame_no,
                                original_width=w,
                                original_height=h,
                                exif_orientation=orientation,
                                image_rgb=None,
                                transforms=None,
                                status="NEEDS_REVIEW",
                                gap_reason=reason,
                            )
                        )
                        gaps.append({"frame": frame_no, "reason": reason})
                        continue

                    oriented = ImageOps.exif_transpose(im)
                    rgb = oriented.convert("RGB")
                    arr = np.ascontiguousarray(np.asarray(rgb, dtype=np.uint8))
                    oh, ow = arr.shape[:2]
                    chain = TransformChain(
                        display_width=float(ow),
                        display_height=float(oh),
                        t_page=make_identity(),
                        t_render=make_identity(),
                        t_roi=make_identity(),
                    )
                    frames.append(
                        ImageFrameUnit(
                            frame_index=frame_no,
                            original_width=w,
                            original_height=h,
                            exif_orientation=orientation,
                            image_rgb=arr,
                            transforms=chain,
                            status="CHECKED",
                            metadata={"mode_original": im.mode, "display_wh": [ow, oh]},
                        )
                    )
                except (OSError, ValueError, EOFError) as exc:
                    reason = f"FRAME_DECODE_ERROR:{type(exc).__name__}"
                    frames.append(
                        ImageFrameUnit(
                            frame_index=frame_no,
                            original_width=0,
                            original_height=0,
                            exif_orientation=1,
                            image_rgb=None,
                            transforms=None,
                            status="FAILED",
                            gap_reason=reason,
                        )
                    )
                    gaps.append({"frame": frame_no, "reason": reason})
    except (UnidentifiedImageError, OSError) as exc:
        reason = f"IMAGE_OPEN_ERROR:{type(exc).__name__}"
        return ImageDocumentResult(
            format_name="UNKNOWN",
            frame_count=0,
            frames=[],
            gaps=[{"frame": None, "reason": reason}],
        )

    return ImageDocumentResult(
        format_name=fmt,
        frame_count=len(frames),
        frames=frames,
        gaps=gaps,
    )
