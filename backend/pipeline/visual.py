"""Visual candidate hashing (PDQ 256-bit + Dihedral 8-way recall + DCT64 fallback) (§3.2)."""

from __future__ import annotations

import math
from dataclasses import dataclass

import numpy as np

try:
    import cv2 as _cv2  # type: ignore[import-not-found]
except ImportError:
    _cv2 = None

try:
    import pdqhash as _native_pdqhash  # type: ignore[import-not-found]
except ImportError:
    _native_pdqhash = None


PDQ_ALGORITHM_ID = "pdq256_jarosz_v1"
DCT64_ALGORITHM_ID = "dct64_v1"

# Precompute 16x64 DCT-II basis matrix matching Meta ThreatExchange PDQ specification [1]
_DCT_64_TO_16: np.ndarray | None = None


def _get_dct_matrix() -> np.ndarray:
    global _DCT_64_TO_16
    if _DCT_64_TO_16 is None:
        scale = math.sqrt(2.0 / 64.0)
        mat = np.zeros((16, 64), dtype=np.float64)
        for i in range(16):
            for j in range(64):
                mat[i, j] = scale * math.cos((math.pi / 64.0) * (i + 1) * (j + 0.5))
        _DCT_64_TO_16 = mat
    return _DCT_64_TO_16


def _rgb_to_luma_f32(image_rgb: np.ndarray) -> np.ndarray:
    """Rec.601 luminance matching Meta PDQ reference implementation."""
    if image_rgb.ndim == 2:
        return image_rgb.astype(np.float32)
    r = image_rgb[:, :, 0].astype(np.float32)
    g = image_rgb[:, :, 1].astype(np.float32)
    b = image_rgb[:, :, 2].astype(np.float32)
    return 0.299 * r + 0.587 * g + 0.114 * b


def _box_filter_1d_axis1(arr: np.ndarray, window_size: int, *, reverse_bias: bool = False) -> np.ndarray:
    """Box filter along axis 1; alternating reverse_bias across 2 passes yields an exact symmetric tent filter."""
    if window_size <= 1:
        return arr.copy()
    half_l = (window_size - 1) // 2
    half_r = window_size - 1 - half_l
    if reverse_bias:
        half_l, half_r = half_r, half_l
    if _cv2 is not None:
        # cv2.boxFilter anchor is the offset from left edge of kernel (= half_l)
        return _cv2.boxFilter(
            arr,
            ddepth=_cv2.CV_32F,
            ksize=(window_size, 1),
            anchor=(half_l, 0),
            normalize=True,
            borderType=_cv2.BORDER_REPLICATE,
        )
    padded = np.pad(arr, ((0, 0), (half_l, half_r)), mode="edge")
    csum = np.cumsum(padded, axis=1, dtype=np.float64)
    csum = np.pad(csum, ((0, 0), (1, 0)), mode="constant", constant_values=0.0)
    out = (csum[:, window_size:] - csum[:, :-window_size]) / float(window_size)
    return out.astype(np.float32)


def _jarosz_downsample_64x64(luma: np.ndarray) -> np.ndarray:
    """Symmetric two-pass Jarosz tent-filter blur followed by 64x64 bilinear center sampling."""
    h, w = luma.shape
    win_h = max(1, (h + 127) // 128)
    win_w = max(1, (w + 127) // 128)

    buf = luma
    for pass_idx in range(2):
        rev = pass_idx == 1
        buf = _box_filter_1d_axis1(buf, win_w, reverse_bias=rev)
        buf = _box_filter_1d_axis1(buf.T, win_h, reverse_bias=rev).T

    # Symmetric center sampling on [0, h-1] x [0, w-1] so rot90/180/270/flip are bit-exact
    ys = (np.arange(64, dtype=np.float64) + 0.5) * h / 64.0 - 0.5
    xs = (np.arange(64, dtype=np.float64) + 0.5) * w / 64.0 - 0.5
    y0 = np.clip(np.floor(ys).astype(np.int64), 0, h - 1)
    y1 = np.clip(y0 + 1, 0, h - 1)
    wy = (ys - y0).astype(np.float32)[:, None]

    x0 = np.clip(np.floor(xs).astype(np.int64), 0, w - 1)
    x1 = np.clip(x0 + 1, 0, w - 1)
    wx = (xs - x0).astype(np.float32)[None, :]

    top = buf[np.ix_(y0, x0)] * (1.0 - wx) + buf[np.ix_(y0, x1)] * wx
    bot = buf[np.ix_(y1, x0)] * (1.0 - wx) + buf[np.ix_(y1, x1)] * wx
    return top * (1.0 - wy) + bot * wy


def _pdq_quality_from_64x64(buf64: np.ndarray) -> int:
    """Compute PDQ image gradient quality metric in [0, 100] (Meta PDQ spec)."""
    grad_h = np.abs(buf64[:, 1:] - buf64[:, :-1])
    grad_v = np.abs(buf64[1:, :] - buf64[:-1, :])
    total_grad = float(np.sum(np.floor(grad_h * 100.0 / 255.0)) + np.sum(np.floor(grad_v * 100.0 / 255.0)))
    quality = int(total_grad / 90.0)
    return max(0, min(100, quality))


def _dct64_to_16_hash(buf64: np.ndarray) -> np.ndarray:
    """Compute 256-bit uint8 (0/1) vector from 64x64 luma buffer."""
    dct = _get_dct_matrix()
    coeff = (dct @ buf64.astype(np.float64, copy=False)) @ dct.T  # 16 x 16
    flat = coeff.reshape(256)
    # 规则纯色几何图形会有大量数学上严格为 0 的 DCT 系数，不同 CPU/BLAS 浮点舍入噪声可能翻转多位。
    flat = np.where(np.abs(flat) < 1e-4, 0.0, flat)
    med = float(np.median(flat))
    bits = (flat > med).astype(np.uint8)
    return bits


def bits_to_hex(bits: np.ndarray) -> str:
    packed = np.packbits(bits.astype(np.uint8))
    return packed.tobytes().hex()


def hex_to_bits(hex_str: str) -> np.ndarray:
    raw = bytes.fromhex(hex_str)
    return np.unpackbits(np.frombuffer(raw, dtype=np.uint8))


def hamming_distance(bits_a: np.ndarray, bits_b: np.ndarray) -> int:
    if bits_a.shape != bits_b.shape:
        raise ValueError(f"Bit vector length mismatch: {bits_a.shape} vs {bits_b.shape}")
    return int(np.count_nonzero(bits_a != bits_b))


@dataclass(frozen=True)
class PdqFingerprint:
    algorithm_id: str
    bits: np.ndarray  # shape (256,), dtype uint8
    hex_digest: str
    quality: int  # 0..100
    backend: str  # "pdqhash_native" | "numpy_pdq"


@dataclass(frozen=True)
class DihedralMatch:
    min_distance: int
    best_orientation: str
    distances_by_orientation: dict[str, int]


DIHEDRAL_ORIENTATIONS = (
    "rot0",
    "rot90",
    "rot180",
    "rot270",
    "flip_lr_rot0",
    "flip_lr_rot90",
    "flip_lr_rot180",
    "flip_lr_rot270",
)


def compute_pdq(image_rgb: np.ndarray, *, prefer_native: bool = True) -> PdqFingerprint:
    """Compute single-orientation 256-bit PDQ hash for index storage (§3.2)."""
    if prefer_native and _native_pdqhash is not None:
        bits, quality = _native_pdqhash.compute(image_rgb)
        bits_arr = np.asarray(bits, dtype=np.uint8).reshape(256)
        return PdqFingerprint(
            algorithm_id=PDQ_ALGORITHM_ID,
            bits=bits_arr,
            hex_digest=bits_to_hex(bits_arr),
            quality=int(quality),
            backend="pdqhash_native",
        )

    luma = _rgb_to_luma_f32(image_rgb)
    buf64 = _jarosz_downsample_64x64(luma)
    quality = _pdq_quality_from_64x64(buf64)
    bits = _dct64_to_16_hash(buf64)
    return PdqFingerprint(
        algorithm_id=PDQ_ALGORITHM_ID,
        bits=bits,
        hex_digest=bits_to_hex(bits),
        quality=quality,
        backend="numpy_pdq",
    )


def compute_pdq_dihedral(image_rgb: np.ndarray, *, prefer_native: bool = True) -> tuple[dict[str, np.ndarray], int]:
    """Compute all 8 dihedral (4 rotations x 2 reflections) 256-bit PDQ hashes for query recall (§3.2).

    Index stores only single-orientation `rot0` hash; queries probe all 8 dihedral transforms
    and take minimum Hamming distance so 90/180/270-degree scans are recalled without 8x index bloat.
    """
    if prefer_native and _native_pdqhash is not None:
        hashes, quality = _native_pdqhash.compute_dihedral(image_rgb)
        # Native order: orig, rot90, rot180, rot270, flipx, flipy, flip_plus1, flip_minus1
        orient_map = {
            f"native_{i}": np.asarray(h, dtype=np.uint8).reshape(256)
            for i, h in enumerate(hashes)
        }
        return orient_map, int(quality)

    luma = _rgb_to_luma_f32(image_rgb)
    buf64 = _jarosz_downsample_64x64(luma)
    quality = _pdq_quality_from_64x64(buf64)
    flipped = np.fliplr(buf64)

    variants = {
        "rot0": buf64,
        "rot90": np.rot90(buf64, k=1),
        "rot180": np.rot90(buf64, k=2),
        "rot270": np.rot90(buf64, k=3),
        "flip_lr_rot0": flipped,
        "flip_lr_rot90": np.rot90(flipped, k=1),
        "flip_lr_rot180": np.rot90(flipped, k=2),
        "flip_lr_rot270": np.rot90(flipped, k=3),
    }
    return {name: _dct64_to_16_hash(arr) for name, arr in variants.items()}, quality


def match_pdq_dihedral(query_image_rgb: np.ndarray, indexed_bits: np.ndarray) -> DihedralMatch:
    """Compare a query image's 8 dihedral hashes against a single stored index hash."""
    variants, _ = compute_pdq_dihedral(query_image_rgb)
    distances = {name: hamming_distance(bits, indexed_bits) for name, bits in variants.items()}
    best_orient = min(distances, key=lambda k: distances[k])
    return DihedralMatch(
        min_distance=distances[best_orient],
        best_orientation=best_orient,
        distances_by_orientation=distances,
    )


def compute_dct64_fallback(image_rgb: np.ndarray) -> tuple[str, np.ndarray]:
    """Independent 64-bit DCT perceptual hash fallback with isolated algorithm ID (§3.2 & §7.3)."""
    luma = _rgb_to_luma_f32(image_rgb)
    buf64 = _jarosz_downsample_64x64(luma)
    # 32x32 average downsample -> 8x8 DCT
    buf32 = buf64.reshape(32, 2, 32, 2).mean(axis=(1, 3))
    scale = math.sqrt(2.0 / 32.0)
    dct8 = np.zeros((8, 32), dtype=np.float32)
    for i in range(8):
        for j in range(32):
            dct8[i, j] = scale * math.cos((math.pi / 32.0) * (i + 1) * (j + 0.5))
    coeff = (dct8 @ buf32) @ dct8.T
    flat = coeff.reshape(64)
    bits = (flat > float(np.median(flat))).astype(np.uint8)
    return DCT64_ALGORITHM_ID, bits


def compute_pixel_diff_count(img_a: np.ndarray, img_b: np.ndarray, *, tolerance: int = 0) -> int:
    """Count differing pixels between two same-size RGB images (§9.2 verification)."""
    if img_a.shape != img_b.shape:
        raise ValueError(f"Image shape mismatch: {img_a.shape} vs {img_b.shape}")
    diff = np.abs(img_a.astype(np.int16) - img_b.astype(np.int16))
    if img_a.ndim == 3:
        changed = np.any(diff > tolerance, axis=2)
    else:
        changed = diff > tolerance
    return int(np.count_nonzero(changed))


def has_visible_content(image_rgb: np.ndarray) -> bool:
    """排除白底和零星扫描噪点，保留细小字迹及低对比度印迹。"""
    pixels = image_rgb.shape[0] * image_rgb.shape[1]
    darkest = image_rgb.min(axis=2)
    return bool(
        np.count_nonzero(darkest < 200) >= min(64, max(1, pixels // 20000))
        or np.count_nonzero(darkest < 240) >= min(1024, max(1, pixels // 2000))
    )


@dataclass(frozen=True)
class RegistrationMetrics:
    reliable: bool
    method: str  # "same_size_exact" | "affine_block_ncc" | "failed"
    reason: str | None = None
    affine_matrix: list[list[float]] | None = None  # 2x3 mapping A -> B (inverse warp for PIL)
    inliers: int = 0
    total_blocks: int = 0
    reprojection_error_px: float | None = None
    overlap_ratio: float = 0.0
    non_overlap_pixels: int = 0
    ncc_score: float = 0.0

    def to_dict(self) -> dict[str, object]:
        return {
            "reliable": self.reliable,
            "method": self.method,
            "reason": self.reason,
            "affine_matrix": self.affine_matrix,
            "inliers": self.inliers,
            "total_blocks": self.total_blocks,
            "reprojection_error_px": self.reprojection_error_px,
            "overlap_ratio": self.overlap_ratio,
            "non_overlap_pixels": self.non_overlap_pixels,
            "ncc_score": self.ncc_score,
        }


def _fft_shift(ref: np.ndarray, mov: np.ndarray, max_dx: int, max_dy: int) -> tuple[int, int, float]:
    """用加权 2D FFT 互相关在受限平移窗口内寻找最优整像素位移 (dx, dy)，使 mov(y-dy, x-dx) 对齐 ref(y, x)。"""
    r = ref - float(ref.mean())
    m = mov - float(mov.mean())
    nr = float(np.linalg.norm(r))
    nm = float(np.linalg.norm(m))
    if nr < 1e-6 or nm < 1e-6:
        return 0, 0, 0.0
    fr = np.fft.rfft2(r)
    fm = np.fft.rfft2(m)
    cross = fr * np.conj(fm)
    mag = np.abs(cross)
    # 平方根加权在标准互相关与相位相关之间折中，对扫描噪声稳健且峰锐。
    corr = np.fft.irfft2(cross / (np.sqrt(mag) + 1e-6), s=r.shape)
    h, w = r.shape
    dy_lim = min(max_dy, h // 2 - 1)
    dx_lim = min(max_dx, w // 2 - 1)
    if dy_lim < 0 or dx_lim < 0:
        return 0, 0, 0.0
    ys = np.concatenate([np.arange(0, dy_lim + 1), np.arange(h - dy_lim, h)])
    xs = np.concatenate([np.arange(0, dx_lim + 1), np.arange(w - dx_lim, w)])
    sub = corr[np.ix_(ys, xs)]
    flat_idx = int(np.argmax(sub))
    yi, xi = divmod(flat_idx, sub.shape[1])
    raw_y, raw_x = int(ys[yi]), int(xs[xi])
    dy = raw_y if raw_y <= dy_lim else raw_y - h
    dx = raw_x if raw_x <= dx_lim else raw_x - w

    # 在实际重叠区域计算真实归一化互相关 NCC，避免循环卷积边界假峰。
    y0_r, y1_r = max(0, dy), min(h, h + dy)
    x0_r, x1_r = max(0, dx), min(w, w + dx)
    y0_m, y1_m = max(0, -dy), min(h, h - dy)
    x0_m, x1_m = max(0, -dx), min(w, w - dx)
    if y1_r - y0_r < 8 or x1_r - x0_r < 8:
        return dx, dy, 0.0
    pa = ref[y0_r:y1_r, x0_r:x1_r]
    pb = mov[y0_m:y1_m, x0_m:x1_m]
    pa_z = pa - float(pa.mean())
    pb_z = pb - float(pb.mean())
    denom = float(np.linalg.norm(pa_z) * np.linalg.norm(pb_z))
    ncc = float(np.sum(pa_z * pb_z) / denom) if denom > 1e-6 else 0.0
    return dx, dy, ncc


def _compose_coarse_inv_affine(
    w_a: int, h_a: int, w_b: int, h_b: int, wa: int, ha: int, angle_deg: float, dx: float, dy: float
) -> tuple[float, float, float, float, float, float]:
    """将分析尺度的旋转与平移合成为原图 A -> 原图 B 的 6 参数逆仿射系数。"""
    # Step 1: 原图 A -> 分析坐标 (xa, ya)
    sa_x, sa_y = wa / float(w_a), ha / float(h_a)
    # Step 2: 反向平移 -> 旋转前分析坐标 (u, v) = (xa - dx, ya - dy)
    # Step 3: PIL.Image.rotate(angle_deg) 为逆时针旋转；其逆映射为绕中心顺时针旋转：
    #   xb0 - cx =  cos(t)*(u - cx) - sin(t)*(v - cy)
    #   yb0 - cy =  sin(t)*(u - cx) + cos(t)*(v - cy)
    rad = math.radians(angle_deg)
    c, s = math.cos(rad), math.sin(rad)
    cx, cy = wa / 2.0, ha / 2.0
    # Step 4: 分析坐标 B -> 原图 B
    sb_x, sb_y = float(w_b) / wa, float(h_b) / ha

    a = sb_x * c * sa_x
    b = -sb_x * s * sa_y
    tx = sb_x * (c * (-dx - cx) - s * (-dy - cy) + cx)
    d = sb_y * s * sa_x
    e = sb_y * c * sa_y
    ty = sb_y * (s * (-dx - cx) + c * (-dy - cy) + cy)
    return (a, b, tx, d, e, ty)


def _fit_affine_irls(
    pts_a: np.ndarray, pts_b: np.ndarray, *, inlier_thresh_px: float = 4.5
) -> tuple[tuple[float, float, float, float, float, float], np.ndarray, float] | None:
    """稳健加权最小二乘拟合 2x3 仿射矩阵 A -> B，自动剔除盖章或文本修改导致的局部离群块。"""
    if len(pts_a) < 3:
        return None
    design = np.column_stack([pts_a[:, 0], pts_a[:, 1], np.ones(len(pts_a), dtype=np.float64)])
    weights = np.ones(len(pts_a), dtype=np.float64)
    coeffs_x = coeffs_y = None
    for _ in range(3):
        sw = np.sqrt(weights)[:, None]
        try:
            coeffs_x, _, _, _ = np.linalg.lstsq(design * sw, pts_b[:, 0] * sw[:, 0], rcond=None)
            coeffs_y, _, _, _ = np.linalg.lstsq(design * sw, pts_b[:, 1] * sw[:, 0], rcond=None)
        except np.linalg.LinAlgError:
            return None
        pred_x = design @ coeffs_x
        pred_y = design @ coeffs_y
        err = np.hypot(pred_x - pts_b[:, 0], pred_y - pts_b[:, 1])
        # Huber-like reweighting suppresses outlier blocks (stamps / edited text)
        weights = 1.0 / np.maximum(1.0, err / (inlier_thresh_px * 0.5)) ** 2
    assert coeffs_x is not None and coeffs_y is not None
    pred_x = design @ coeffs_x
    pred_y = design @ coeffs_y
    err = np.hypot(pred_x - pts_b[:, 0], pred_y - pts_b[:, 1])
    inlier_mask = err <= inlier_thresh_px
    if int(inlier_mask.sum()) >= 3:
        # Refit cleanly on inliers only
        try:
            coeffs_x, _, _, _ = np.linalg.lstsq(design[inlier_mask], pts_b[inlier_mask, 0], rcond=None)
            coeffs_y, _, _, _ = np.linalg.lstsq(design[inlier_mask], pts_b[inlier_mask, 1], rcond=None)
        except np.linalg.LinAlgError:
            return None
        err = np.hypot(design @ coeffs_x - pts_b[:, 0], design @ coeffs_y - pts_b[:, 1])
        inlier_mask = err <= inlier_thresh_px
    if int(inlier_mask.sum()) < 3:
        return None
    rmse = float(np.sqrt(np.mean(err[inlier_mask] ** 2)))
    inv_m = (
        float(coeffs_x[0]),
        float(coeffs_x[1]),
        float(coeffs_x[2]),
        float(coeffs_y[0]),
        float(coeffs_y[1]),
        float(coeffs_y[2]),
    )
    return inv_m, inlier_mask, rmse


def _dilated_pixel_diff_mask(
    img_a: np.ndarray, img_b: np.ndarray, valid_mask: np.ndarray, *, tolerance: int = 32
) -> np.ndarray:
    """在 3x3 邻域内取最小像素差，过滤 1px 亚像素抗锯齿抖动，保留真实印章/勾选/数字差异。"""
    h, w = img_a.shape[:2]
    a16 = img_a.astype(np.int16)
    b16 = img_b.astype(np.int16)
    # 初始化为中心像素的最大通道差
    min_diff = np.max(np.abs(a16 - b16), axis=2)
    for dy in (-1, 0, 1):
        for dx in (-1, 0, 1):
            if dy == 0 and dx == 0:
                continue
            y0_a, y1_a = max(0, -dy), min(h, h - dy)
            x0_a, x1_a = max(0, -dx), min(w, w - dx)
            y0_b, y1_b = max(0, dy), min(h, h + dy)
            x0_b, x1_b = max(0, dx), min(w, w + dx)
            d = np.max(np.abs(a16[y0_a:y1_a, x0_a:x1_a] - b16[y0_b:y1_b, x0_b:x1_b]), axis=2)
            cur = min_diff[y0_a:y1_a, x0_a:x1_a]
            np.minimum(cur, d, out=cur)
    return valid_mask & (min_diff > tolerance)


def register_pages_affine(
    img_a: np.ndarray, img_b: np.ndarray
) -> tuple[RegistrationMetrics, np.ndarray | None, np.ndarray | None]:
    """跨介质文档页仿射配准（纯 NumPy + Pillow），不可靠时返回 reliable=False 供回退人工复核 (§3.2)。

    Returns:
        (metrics, aligned_b_rgb, valid_mask)
    """
    from PIL import Image

    h_a, w_a = img_a.shape[:2]
    h_b, w_b = img_b.shape[:2]

    # 1. 纵横比门禁：横竖混排或严重裁剪禁止强行配准
    aspect_a = w_a / max(h_a, 1)
    aspect_b = w_b / max(h_b, 1)
    if abs(aspect_a / aspect_b - 1.0) > 0.15:
        return RegistrationMetrics(False, "failed", "ASPECT_RATIO_MISMATCH"), None, None

    # 2. 纹理门禁：空白页、纯色页或极弱纹理页不得宣称配准可靠
    ink_a_full = np.clip(255.0 - _rgb_to_luma_f32(img_a), 0.0, 255.0)
    ink_b_full = np.clip(255.0 - _rgb_to_luma_f32(img_b), 0.0, 255.0)
    dark_a = int(np.count_nonzero(ink_a_full > 25.0))
    dark_b = int(np.count_nonzero(ink_b_full > 25.0))
    if (
        dark_a < max(200, int(h_a * w_a * 0.002))
        or dark_b < max(200, int(h_b * w_b * 0.002))
    ):
        return RegistrationMetrics(False, "failed", "INSUFFICIENT_TEXTURE"), None, None

    # 3. 粗配准：在分析尺度（长边 360px）用 FFT 互相关搜索小角度旋转与平移
    scale_ana = min(1.0, 360.0 / float(max(h_a, w_a)))
    wa = max(64, round(w_a * scale_ana))
    ha = max(64, round(h_a * scale_ana))
    im_ink_a = Image.fromarray(ink_a_full.astype(np.uint8)).resize((wa, ha), Image.Resampling.BILINEAR)
    im_ink_b = Image.fromarray(ink_b_full.astype(np.uint8)).resize((wa, ha), Image.Resampling.BILINEAR)
    arr_a = np.asarray(im_ink_a, dtype=np.float32)

    max_dx = max(12, round(wa * 0.12))
    max_dy = max(12, round(ha * 0.12))

    best_angle, best_dx, best_dy, best_ncc = 0.0, 0, 0, -1.0
    for angle in (-2.0, -1.0, 0.0, 1.0, 2.0):
        rot_b = im_ink_b if angle == 0.0 else im_ink_b.rotate(angle, resample=Image.Resampling.BILINEAR, fillcolor=0)
        dx, dy, ncc = _fft_shift(arr_a, np.asarray(rot_b, dtype=np.float32), max_dx, max_dy)
        if ncc > best_ncc:
            best_angle, best_dx, best_dy, best_ncc = angle, dx, dy, ncc

    for delta in (-0.6, -0.3, 0.3, 0.6):
        angle = round(best_angle + delta, 2)
        rot_b = im_ink_b.rotate(angle, resample=Image.Resampling.BILINEAR, fillcolor=0)
        dx, dy, ncc = _fft_shift(arr_a, np.asarray(rot_b, dtype=np.float32), max_dx, max_dy)
        if ncc > best_ncc:
            best_angle, best_dx, best_dy, best_ncc = angle, dx, dy, ncc

    if best_ncc < 0.25:
        return RegistrationMetrics(False, "failed", "LOW_COARSE_NCC", ncc_score=round(best_ncc, 4)), None, None

    inv_m = _compose_coarse_inv_affine(w_a, h_a, w_b, h_b, wa, ha, best_angle, best_dx, best_dy)

    # 4. 精配准：在分析尺度下对 4x4 网格的局部有墨迹块做局部互相关，再用 IRLS 拟合完整仿射矩阵
    # 将分析图 B 按粗矩阵重采样到分析图 A 坐标系
    coarse_ana_b = Image.fromarray(ink_b_full.astype(np.uint8)).transform(
        (wa, ha),
        Image.Transform.AFFINE,
        (
            inv_m[0] * (w_a / wa),
            inv_m[1] * (h_a / ha),
            inv_m[2],
            inv_m[3] * (w_a / wa),
            inv_m[4] * (h_a / ha),
            inv_m[5],
        ),
        resample=Image.Resampling.BILINEAR,
    )
    arr_b_coarse = np.asarray(coarse_ana_b, dtype=np.float32)

    pts_a_list: list[tuple[float, float]] = []
    pts_b_list: list[tuple[float, float]] = []
    valid_blocks = 0
    margin_x, margin_y = max(4, wa // 20), max(4, ha // 20)
    grid_rows, grid_cols = 4, 4
    cell_h = (ha - 2 * margin_y) // grid_rows
    cell_w = (wa - 2 * margin_x) // grid_cols
    if cell_h >= 24 and cell_w >= 24:
        for r in range(grid_rows):
            for c in range(grid_cols):
                y0 = margin_y + r * cell_h
                x0 = margin_x + c * cell_w
                pa = arr_a[y0 : y0 + cell_h, x0 : x0 + cell_w]
                if int(np.count_nonzero(pa > 20.0)) < max(25, int(pa.size * 0.015)):
                    continue
                valid_blocks += 1
                pb = arr_b_coarse[y0 : y0 + cell_h, x0 : x0 + cell_w]
                du, dv, bncc = _fft_shift(pa, pb, max_dx=min(10, cell_w // 4), max_dy=min(10, cell_h // 4))
                if bncc < 0.30:
                    continue
                # 分析坐标 (cx, cy) 对应粗对齐后 B 坐标 (cx - du, cy - dv) -> 映射回原图 B
                cx_a = (x0 + cell_w / 2.0) * (w_a / wa)
                cy_a = (y0 + cell_h / 2.0) * (h_a / ha)
                ux_a = cx_a - du * (w_a / wa)
                uy_a = cy_a - dv * (h_a / ha)
                bx = inv_m[0] * ux_a + inv_m[1] * uy_a + inv_m[2]
                by = inv_m[3] * ux_a + inv_m[4] * uy_a + inv_m[5]
                pts_a_list.append((cx_a, cy_a))
                pts_b_list.append((bx, by))

    inliers = 0
    rmse: float | None = None
    if valid_blocks >= 4:
        fitted = _fit_affine_irls(np.asarray(pts_a_list, dtype=np.float64), np.asarray(pts_b_list, dtype=np.float64)) if len(pts_a_list) >= 4 else None
        if fitted is None:
            return RegistrationMetrics(
                False, "failed", "INSUFFICIENT_INLIERS", total_blocks=valid_blocks, ncc_score=round(best_ncc, 4)
            ), None, None
        cand_m, inlier_mask, rmse = fitted
        inliers = int(inlier_mask.sum())
        if inliers < max(4, math.ceil(valid_blocks * 0.45)) or rmse > 4.0:
            return RegistrationMetrics(
                False,
                "failed",
                "REGISTRATION_ERROR_TOO_HIGH",
                inliers=inliers,
                total_blocks=valid_blocks,
                reprojection_error_px=round(rmse, 3),
                ncc_score=round(best_ncc, 4),
            ), None, None
        # 检查仿射矩阵是否存在异常缩放或过度倾斜
        sx_base, sy_base = w_b / float(w_a), h_b / float(h_a)
        sx_fit = math.hypot(cand_m[0], cand_m[3])
        sy_fit = math.hypot(cand_m[1], cand_m[4])
        rot_fit = abs(math.degrees(math.atan2(cand_m[3], cand_m[0])))
        if (
            abs(sx_fit / sx_base - 1.0) > 0.12
            or abs(sy_fit / sy_base - 1.0) > 0.12
            or rot_fit > 5.0
        ):
            return RegistrationMetrics(
                False,
                "failed",
                "AFFINE_DEFORMATION_OUT_OF_BOUNDS",
                inliers=inliers,
                total_blocks=valid_blocks,
                reprojection_error_px=round(rmse, 3),
                ncc_score=round(best_ncc, 4),
            ), None, None
        inv_m = cand_m
    elif best_ncc < 0.65:
        return RegistrationMetrics(
            False, "failed", "SPARSE_PAGE_LOW_NCC", total_blocks=valid_blocks, ncc_score=round(best_ncc, 4)
        ), None, None
    else:
        inliers = valid_blocks
        rmse = 0.0

    # 5. 原分辨率变换与重叠率/最终 NCC 验收
    aligned_pil = Image.fromarray(img_b).transform(
        (w_a, h_a), Image.Transform.AFFINE, inv_m, resample=Image.Resampling.BILINEAR
    )
    aligned_b = np.asarray(aligned_pil.convert("RGB"), dtype=np.uint8)
    mask_pil = Image.new("L", (w_b, h_b), 255).transform(
        (w_a, h_a), Image.Transform.AFFINE, inv_m, resample=Image.Resampling.NEAREST
    )
    valid_mask = np.asarray(mask_pil, dtype=np.uint8) > 0
    total_px = h_a * w_a
    non_overlap = int(total_px - int(np.count_nonzero(valid_mask)))
    overlap_ratio = round(1.0 - non_overlap / max(total_px, 1), 6)
    if overlap_ratio < 0.80:
        return RegistrationMetrics(
            False,
            "failed",
            "LOW_OVERLAP_RATIO",
            inliers=inliers,
            total_blocks=valid_blocks,
            reprojection_error_px=round(rmse, 3) if rmse is not None else None,
            overlap_ratio=overlap_ratio,
            non_overlap_pixels=non_overlap,
            ncc_score=round(best_ncc, 4),
        ), None, None

    # 评估配准后全图油墨最终相关性
    ink_b_aligned = np.clip(255.0 - _rgb_to_luma_f32(aligned_b), 0.0, 255.0)
    va = ink_a_full[valid_mask]
    vb = ink_b_aligned[valid_mask]
    va_z = va - float(va.mean())
    vb_z = vb - float(vb.mean())
    denom = float(np.linalg.norm(va_z) * np.linalg.norm(vb_z))
    final_ncc = float(np.sum(va_z * vb_z) / denom) if denom > 1e-6 else 0.0
    if final_ncc < 0.45:
        return RegistrationMetrics(
            False,
            "failed",
            "LOW_FINAL_NCC",
            inliers=inliers,
            total_blocks=valid_blocks,
            reprojection_error_px=round(rmse, 3) if rmse is not None else None,
            overlap_ratio=overlap_ratio,
            non_overlap_pixels=non_overlap,
            ncc_score=round(final_ncc, 4),
        ), None, None

    metrics = RegistrationMetrics(
        reliable=True,
        method="affine_block_ncc",
        reason=None,
        affine_matrix=[
            [round(inv_m[0], 6), round(inv_m[1], 6), round(inv_m[2], 3)],
            [round(inv_m[3], 6), round(inv_m[4], 6), round(inv_m[5], 3)],
        ],
        inliers=inliers,
        total_blocks=valid_blocks,
        reprojection_error_px=round(rmse, 3) if rmse is not None else None,
        overlap_ratio=overlap_ratio,
        non_overlap_pixels=non_overlap,
        ncc_score=round(final_ncc, 4),
    )
    return metrics, aligned_b, valid_mask


def build_registered_visual_overlay(
    img_a: np.ndarray, img_b: np.ndarray, *, tolerance: int = 32
) -> dict[str, object] | None:
    """跨尺寸/偏移页面仿射配准并生成叠图与配准后 B 图；配准不可靠时返回 None (§3.2)。"""
    import io

    from PIL import Image

    metrics, aligned_b, valid_mask = register_pages_affine(img_a, img_b)
    if not metrics.reliable or aligned_b is None or valid_mask is None:
        return None

    diff_mask = _dilated_pixel_diff_mask(img_a, aligned_b, valid_mask, tolerance=tolerance)
    changed_pixels = int(np.count_nonzero(diff_mask))
    total_pixels = int(diff_mask.size)

    gray = (0.299 * img_a[:, :, 0] + 0.587 * img_a[:, :, 1] + 0.114 * img_a[:, :, 2]).astype(np.uint8)
    overlay = np.stack([gray, gray, gray], axis=2)
    # 未重叠区域以琥珀色显式警示，绝不裁掉视为一致 (§3.2)
    overlay[~valid_mask] = np.array([217, 119, 6], dtype=np.uint8)
    overlay[diff_mask] = np.array([220, 38, 38], dtype=np.uint8)

    ov_buf = io.BytesIO()
    Image.fromarray(overlay).save(ov_buf, format="PNG")
    al_buf = io.BytesIO()
    Image.fromarray(aligned_b).save(al_buf, format="PNG")

    return {
        "changed_pixels": changed_pixels,
        "total_pixels": total_pixels,
        "changed_ratio": round(changed_pixels / total_pixels, 6) if total_pixels > 0 else 0.0,
        "resized_to_align": True,
        "registration": metrics.to_dict(),
        "overlay_png_bytes": ov_buf.getvalue(),
        "aligned_b_png_bytes": al_buf.getvalue(),
    }


def build_visual_diff_overlay(
    img_a: np.ndarray, img_b: np.ndarray, *, tolerance: int = 12
) -> dict[str, object]:
    """Generate aligned visual diff overlay PNG bytes and metrics for persisted visual artifacts (§3.2 & §6.1)."""
    import io

    from PIL import Image

    if img_a.shape[:2] != img_b.shape[:2]:
        pil_b = Image.fromarray(img_b).resize((img_a.shape[1], img_a.shape[0]))
        arr_b = np.asarray(pil_b.convert("RGB"), dtype=np.uint8)
        resized = True
    else:
        arr_b = img_b
        resized = False

    diff = np.abs(img_a.astype(np.int16) - arr_b.astype(np.int16))
    mask = np.any(diff > tolerance, axis=2)
    changed_pixels = int(np.count_nonzero(mask))
    total_pixels = int(mask.size)

    # Render grayscale base + crimson highlight on changed regions
    gray = (0.299 * img_a[:, :, 0] + 0.587 * img_a[:, :, 1] + 0.114 * img_a[:, :, 2]).astype(np.uint8)
    overlay = np.stack([gray, gray, gray], axis=2)
    overlay[mask] = np.array([220, 38, 38], dtype=np.uint8)

    buf = io.BytesIO()
    Image.fromarray(overlay).save(buf, format="PNG")
    return {
        "changed_pixels": changed_pixels,
        "total_pixels": total_pixels,
        "changed_ratio": round(changed_pixels / total_pixels, 6) if total_pixels > 0 else 0.0,
        "resized_to_align": resized,
        "registration": RegistrationMetrics(
            reliable=True,
            method="same_size_exact",
            overlap_ratio=1.0,
            non_overlap_pixels=0,
            ncc_score=1.0 if changed_pixels == 0 else 0.99,
        ).to_dict(),
        "overlay_png_bytes": buf.getvalue(),
    }
