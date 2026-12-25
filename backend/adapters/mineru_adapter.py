"""本地 MinerU 环境校验、多硬件常驻进程边界与 Middle JSON 物理来源映射。"""

from __future__ import annotations

import atexit
import hashlib
import json
import os
import subprocess
import tempfile
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from typing import Any

import numpy as np
import yaml
from PIL import Image
from pypdfium2 import PdfiumError

from backend.adapters.pdf_adapter import PdfAdapter
from backend.core.runtime_settings import (
    RuntimeSettings,
    normalize_mineru_model_base_dir,
)
from backend.pipeline.diff import HeaderFooterItem, StitchedDocument
from backend.pipeline.table_fields import physical_cells
from backend.pipeline.visual import has_visible_content

WORKER = Path(__file__).resolve().parents[1] / "pipeline" / "mineru_worker.py"
MANIFEST = WORKER.with_name("mineru_manifest.json")
RUNTIME = WORKER.parents[2] / "runtime"
MODELS_DIR = WORKER.parents[2] / "models"
MINERU_ADAPTER_VERSION = "mineru_middle_2.0_v9"
ANNOTATION_REVIEW_REASONS = {
    "MINERU_PDF_SIGNATURE_REVIEW",
    "MINERU_PDF_STAMP_REVIEW",
    "MINERU_PDF_ANNOTATION_REVIEW",
}
AUXILIARY = {"header", "footer", "page_number"}
SUPPORTED_FORMATS = {"pdf", "ofd", "jpg", "jpeg", "png", "webp", "tif", "tiff", "image"}
TEXT_CHANNELS = {"text", "critical_fields", "header_footer"}
SUPPORTED_TIERS = ("flash", "basic", "standard", "advanced")
VLM_TIERS = frozenset({"standard", "advanced"})

_BASE_ENV_ALLOWLIST = frozenset(
    {"PATH", "SYSTEMROOT", "WINDIR", "TMP", "TEMP", "TMPDIR", "LANG", "LC_ALL", "XDG_RUNTIME_DIR"}
)
_HARDWARE_ENV_ALLOWLIST = frozenset(
    {
        "MINERU_LLAMA_CPP_BACKEND",
        "CUDA_VISIBLE_DEVICES",
        "HIP_VISIBLE_DEVICES",
        "ROCR_VISIBLE_DEVICES",
        "ZE_AFFINITY_MASK",
        "ASCEND_RT_VISIBLE_DEVICES",
        "GGML_VK_VISIBLE_DEVICES",
        "VK_DRIVER_FILES",
        "VK_ICD_FILENAMES",
        "VK_LOADER_VENDOR_ID_FILTER",
        "VK_LOADER_DEVICE_ID_FILTER",
        "MESA_VK_DEVICE_SELECT",
        "GGML_VK_SERIALIZE_SUBMISSIONS",
    }
)

_DEFAULT_SETTINGS = RuntimeSettings()
_PROBE_CACHE_LOCK = threading.Lock()
_PROBE_CACHE: dict[tuple[Any, ...], tuple[float, dict[str, Any]]] = {}
_PROBE_TTL_SECONDS = 30.0


class MineruUnavailableError(RuntimeError):
    """离线环境、版本或模型不匹配。"""


class MineruParseError(RuntimeError):
    """解析进程失败或页映射无法核实。"""


@dataclass(frozen=True)
class MineruParseResult:
    """单次文档解析输出与实际执行硬件摘要。"""

    pages: list[dict]
    runtime: dict[str, Any]


def mineru_tier(config: dict, fmt: str = "pdf") -> str:
    if fmt == "ofd":
        return "flash"
    explicit = str((config.get("ocr") or {}).get("tier") or "auto").strip().lower()
    if explicit in SUPPORTED_TIERS:
        return explicit
    if config["compare_mode"] in ("pair_diff", "folder_pair_diff"):
        return "basic"
    return "flash" if config.get("quality_tier") == "fast_similarity" else "basic"


def require_tier_available(runtime: dict[str, Any], tier: str) -> None:
    """校验目标档位在当前离线环境中可用；高档位缺本地 VLM 权重时显式报错不降级。"""
    if tier not in SUPPORTED_TIERS:
        raise MineruUnavailableError(f"不支持的 MinerU 档位: {tier!r}")
    available = tuple(runtime.get("available_tiers") or ("flash", "basic"))
    if tier not in available:
        base_dir = runtime.get("model_base_dir") or "模型目录"
        raise MineruUnavailableError(
            f"当前离线环境未就绪 {tier} 档位所需的本地 VLM 模型（请在 {base_dir} 下准备 "
            "MinerU2.5-Pro-2605-1.2B-GGUF 权重或使用 flash / basic 档位）"
        )


def _hardware_supports_auto_vlm(hw: dict[str, Any]) -> bool:
    """判断当前硬件是否满足自动升档到本地 Standard VLM 的稳定加速条件。"""
    if not hw.get("available"):
        return False
    recommended = set(hw.get("recommended_tiers") or ())
    if "standard" not in recommended:
        return False
    onnx_sel = (hw.get("onnx") or {}).get("selected_device")
    if isinstance(onnx_sel, dict) and onnx_sel.get("device") == "gpu":
        return True
    torch_sel = (hw.get("torch") or {}).get("selected_device")
    if isinstance(torch_sel, dict):
        dev = str(torch_sel.get("device") or "cpu").split(":", 1)[0]
        if dev != "cpu":
            return True
    return False


def resolve_upgrade_chain(
    base_tier: str,
    mode: str,
    runtime: dict[str, Any],
    settings: RuntimeSettings = _DEFAULT_SETTINGS,
) -> list[str]:
    """按硬件能力与本地模型就绪情况计算高于 base_tier 的有序智能升档链。"""
    norm_mode = (mode or "auto").strip().lower()
    if norm_mode == "off" or base_tier not in SUPPORTED_TIERS:
        return []
    available = [t for t in SUPPORTED_TIERS if t in (runtime.get("available_tiers") or ("flash", "basic"))]
    if not available:
        return []

    if norm_mode == "auto":
        max_tier = "basic"
        if "standard" in available and _hardware_supports_auto_vlm(probe_hardware(settings)):
            max_tier = "standard"
    elif norm_mode in SUPPORTED_TIERS:
        max_tier = norm_mode
    else:
        return []

    base_idx = SUPPORTED_TIERS.index(base_tier)
    max_idx = SUPPORTED_TIERS.index(max_tier)
    return [
        t
        for idx, t in enumerate(SUPPORTED_TIERS)
        if base_idx < idx <= max_idx and t in available
    ]


def _env_dir(settings: RuntimeSettings = _DEFAULT_SETTINGS) -> Path:
    if settings.mineru_env_dir:
        return Path(settings.mineru_env_dir).expanduser().resolve()
    return RUNTIME / "mineru-env"


def _home_dir(settings: RuntimeSettings = _DEFAULT_SETTINGS) -> Path:
    if settings.mineru_home_dir:
        return Path(settings.mineru_home_dir).expanduser().resolve()
    return RUNTIME / "mineru-home"


def _model_base_dir(settings: RuntimeSettings = _DEFAULT_SETTINGS) -> Path:
    if settings.mineru_model_dir:
        return normalize_mineru_model_base_dir(settings.mineru_model_dir)
    return MODELS_DIR / "mineru"


def resolved_paths(settings: RuntimeSettings = _DEFAULT_SETTINGS) -> dict[str, str]:
    env_dir = _env_dir(settings)
    home_dir = _home_dir(settings)
    model_base = _model_base_dir(settings)
    return {
        "mineru_env_dir": str(env_dir),
        "mineru_home_dir": str(home_dir),
        "mineru_model_base_dir": str(model_base),
        "mineru_onnx_model_dir": str(model_base / "MinerU-4_models_onnx"),
        "mineru_torch_model_dir": str(model_base / "MinerU-4_models_torch"),
        "mineru_vlm_gguf_dir": str(model_base / "MinerU2.5-Pro-2605-1.2B-GGUF"),
        "mineru_vlm_model_dir": str(model_base / "MinerU2.5-Pro-2605-1.2B"),
    }


def _python(settings: RuntimeSettings = _DEFAULT_SETTINGS) -> Path:
    env = _env_dir(settings)
    candidates = (
        (env / "python.exe", env / "Scripts/python.exe")
        if os.name == "nt"
        else (env / "bin/python3.11", env / "bin/python3", env / "bin/python")
    )
    for candidate in candidates:
        if candidate.is_file():
            return candidate
    return candidates[-1]


def _site_packages(env_dir: Path) -> Path:
    if os.name == "nt":
        return env_dir / "Lib" / "site-packages"
    default = env_dir / "lib/python3.11/site-packages"
    if default.is_dir():
        return default
    lib_dir = env_dir / "lib"
    if lib_dir.is_dir():
        for candidate in sorted(lib_dir.glob("python3.*/site-packages")):
            if candidate.is_dir():
                return candidate
    return default


def _normalize_dist_name(name: str) -> str:
    return name.strip().lower().replace("-", "_")


def _scan_installed_packages(packages: Path) -> dict[str, str]:
    installed: dict[str, str] = {}
    if not packages.is_dir():
        return installed
    for entry in packages.glob("*.dist-info"):
        if not (entry / "METADATA").is_file():
            continue
        stem = entry.name[: -len(".dist-info")]
        raw_name, sep, ver = stem.rpartition("-")
        if sep and raw_name and ver:
            installed[_normalize_dist_name(raw_name)] = ver
    return installed


@lru_cache(maxsize=64)
def _file_digest(path: Path, size: int, mtime: int) -> str:
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def _verify_file(path: Path, expected_sha256: str | None, *, verify_hash: bool) -> None:
    stat = path.stat()
    if stat.st_size <= 0:
        raise MineruUnavailableError(f"MinerU 模型或字典文件为空: {path.name}")
    if (
        verify_hash
        and expected_sha256 is not None
        and _file_digest(path, stat.st_size, stat.st_mtime_ns) != expected_sha256
    ):
        raise MineruUnavailableError(f"MinerU 模型或字典校验失败: {path.name}")


def _verify_onnx_models(
    onnx_dir: Path, manifest: dict[str, Any], *, verify_hash: bool
) -> None:
    for rel_name, digest in manifest["models"].items():
        path = onnx_dir / rel_name
        if not path.is_file():
            raise MineruUnavailableError(f"缺少 MinerU ONNX 模型文件: {onnx_dir / rel_name}")
        _verify_file(path, digest, verify_hash=verify_hash)


def _verify_torch_models(torch_dir: Path, manifest: dict[str, Any]) -> None:
    required = manifest.get("torch_required_paths") or []
    if not torch_dir.is_dir():
        raise MineruUnavailableError(f"缺少 MinerU PyTorch 模型目录: {torch_dir}")
    for rel_name in required:
        target = torch_dir / rel_name
        if target.is_dir():
            if not any(target.iterdir()):
                raise MineruUnavailableError(f"MinerU PyTorch 模型目录为空: {target}")
        elif target.is_file():
            if target.stat().st_size <= 0:
                raise MineruUnavailableError(f"MinerU PyTorch 模型文件为空: {target}")
        else:
            raise MineruUnavailableError(f"缺少 MinerU PyTorch 模型文件: {target}")


def _detect_local_vlm(
    model_base: Path, installed: dict[str, str], manifest: dict[str, Any]
) -> tuple[bool, list[str]]:
    """探测本地离线 VLM 引擎与权重是否就绪，决定是否开放 standard / advanced 档位。"""
    ready_engines: list[str] = []
    gguf_dir = model_base / "MinerU2.5-Pro-2605-1.2B-GGUF"
    gguf_required = manifest.get("vlm_gguf_required_paths") or []
    if (
        _normalize_dist_name("mineru-llama-cpp") in installed
        and gguf_dir.is_dir()
        and gguf_required
        and all((gguf_dir / rel).is_file() and (gguf_dir / rel).stat().st_size > 0 for rel in gguf_required)
    ):
        ready_engines.append("llama-cpp")

    hf_dir = model_base / "MinerU2.5-Pro-2605-1.2B"
    hf_required = manifest.get("vlm_hf_required_paths") or ["config.json"]
    if hf_dir.is_dir() and all(
        (hf_dir / rel).is_file() and (hf_dir / rel).stat().st_size > 0 for rel in hf_required
    ):
        for pkg_name, engine_name in (
            ("vllm", "vllm"),
            ("lmdeploy", "lmdeploy"),
            ("mlx-vlm", "mlx"),
        ):
            if _normalize_dist_name(pkg_name) in installed:
                ready_engines.append(engine_name)
    return bool(ready_engines), ready_engines


def verify_runtime(settings: RuntimeSettings = _DEFAULT_SETTINGS) -> dict[str, Any]:
    """按部署清单与当前运行时配置校验真实文件。缓存按路径、大小和纳秒修改时间失效。"""
    cfg = settings
    env = _env_dir(cfg)
    packages = _site_packages(env)
    model_base = _model_base_dir(cfg)
    onnx_models = model_base / "MinerU-4_models_onnx"
    torch_models = model_base / "MinerU-4_models_torch"
    try:
        raw = MANIFEST.read_bytes()
        manifest = json.loads(raw)
        if not _python(cfg).is_file() or not WORKER.is_file():
            raise MineruUnavailableError(f"缺少 MinerU 解析环境: {env}")
        worker_hash = hashlib.sha256(WORKER.read_bytes()).hexdigest()
        installed = _scan_installed_packages(packages)
        pkg_versions: dict[str, str] = {}
        for name, expected_ver in manifest["packages"].items():
            actual = installed.get(_normalize_dist_name(name))
            if actual != expected_ver:
                raise MineruUnavailableError(
                    f"MinerU 依赖版本不匹配: 期望 {name}=={expected_ver}，实际 {actual or '未安装'}"
                )
            pkg_versions[name] = actual

        onnx_specs: dict[str, str] = manifest["onnx_runtimes"]
        detected_ort: dict[str, str] = {}
        for ort_name, expected_ver in onnx_specs.items():
            actual = installed.get(_normalize_dist_name(ort_name))
            if actual is None:
                continue
            if expected_ver != "*" and actual != expected_ver:
                continue
            detected_ort[ort_name] = actual
        for opt_name in manifest.get("optional_packages") or []:
            actual = installed.get(_normalize_dist_name(opt_name))
            if actual is not None:
                pkg_versions[opt_name] = actual

        dict_path = packages / "mineru/model/ocr/data/ppocrv6_dict.txt"
        if not dict_path.is_file():
            raise MineruUnavailableError("缺少 MinerU OCR 字典文件")
        _verify_file(dict_path, manifest["dictionary"], verify_hash=cfg.verify_manifest)

        has_torch_pkg = "torch" in pkg_versions
        validated_backends: list[str] = []
        if cfg.small_backend == "onnx":
            if not detected_ort:
                raise MineruUnavailableError("缺少兼容的 ONNX Runtime 运行时包")
            _verify_onnx_models(onnx_models, manifest, verify_hash=cfg.verify_manifest)
            validated_backends.append("onnx")
        elif cfg.small_backend == "torch":
            if not has_torch_pkg:
                raise MineruUnavailableError("small_backend=torch 需要独立环境中安装 torch")
            _verify_torch_models(torch_models, manifest)
            validated_backends.append("torch")
        else:
            onnx_err: MineruUnavailableError | None = None
            if detected_ort and onnx_models.is_dir():
                try:
                    _verify_onnx_models(onnx_models, manifest, verify_hash=cfg.verify_manifest)
                    validated_backends.append("onnx")
                except MineruUnavailableError as exc:
                    onnx_err = exc
            if has_torch_pkg and torch_models.is_dir():
                try:
                    _verify_torch_models(torch_models, manifest)
                    validated_backends.append("torch")
                except MineruUnavailableError:
                    pass
            if not validated_backends:
                if onnx_err is not None:
                    raise onnx_err
                if not detected_ort and not has_torch_pkg:
                    raise MineruUnavailableError("缺少兼容的 ONNX Runtime 或 PyTorch 运行时")
                raise MineruUnavailableError(f"缺少有效的本地 MinerU 模型目录: {onnx_models}")

        pkg_versions.update(detected_ort)
        vlm_available, vlm_engines = _detect_local_vlm(model_base, installed, manifest)
        available_tiers = list(SUPPORTED_TIERS) if vlm_available else ["flash", "basic"]
    except MineruUnavailableError:
        raise
    except (OSError, ValueError, KeyError) as exc:
        raise MineruUnavailableError("缺少有效的本地 MinerU 模型或清单") from exc

    intra, inter = cfg.resolved_threads()
    return {
        **pkg_versions,
        "manifest_sha256": hashlib.sha256(raw).hexdigest(),
        "worker_sha256": worker_hash,
        "model_base_dir": str(model_base),
        "verify_manifest": cfg.verify_manifest,
        "device_mode": cfg.device_mode,
        "small_backend": cfg.small_backend,
        "validated_backends": validated_backends,
        "available_tiers": available_tiers,
        "vlm_available": vlm_available,
        "vlm_engines": vlm_engines,
        "intra_op_threads": intra,
        "inter_op_threads": inter,
    }


def capability(
    settings: RuntimeSettings = _DEFAULT_SETTINGS, *, include_hardware: bool = False
) -> dict[str, Any]:
    try:
        runtime = verify_runtime(settings)
    except MineruUnavailableError as exc:
        result: dict[str, Any] = {
            "available": False,
            "reason": str(exc),
            "paths": resolved_paths(settings),
        }
        if include_hardware and _python(settings).is_file():
            result["hardware"] = probe_hardware(settings)
        return result
    result = {
        "available": True,
        "reason": None,
        "runtime": runtime,
        "paths": resolved_paths(settings),
    }
    if include_hardware:
        result["hardware"] = probe_hardware(settings)
    return result


def _prepare_offline_config(home: Path) -> Path | None:
    """在可写 MINERU_HOME 下维护纯离线 config.yaml，使 MinerU 原生校准持久化生效。"""
    config_path = home / "config.yaml"
    try:
        home.mkdir(parents=True, exist_ok=True)
        current: dict[str, Any] = {}
        if config_path.is_file():
            loaded = yaml.safe_load(config_path.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                current = loaded
        model = current.get("model")
        if not isinstance(model, dict):
            model = {}
        changed = False
        if model.get("source") != "local":
            model["source"] = "local"
            changed = True
        if model.get("onnx_device") not in {"auto", "cpu", "gpu"}:
            model["onnx_device"] = "auto"
            changed = True
        vlm = model.get("vlm")
        if isinstance(vlm, dict) and vlm.get("server_url"):
            vlm["server_url"] = ""
            changed = True
        if changed or not config_path.is_file():
            current["model"] = model
            fd, tmp = tempfile.mkstemp(prefix=".mineru-cfg.", suffix=".tmp", dir=home)
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as stream:
                    yaml.safe_dump(current, stream, allow_unicode=True, sort_keys=False)
                os.replace(tmp, config_path)
            finally:
                if os.path.exists(tmp):
                    os.unlink(tmp)
        return config_path
    except (OSError, ValueError, yaml.YAMLError):
        return None


def _environment(settings: RuntimeSettings = _DEFAULT_SETTINGS) -> dict[str, str]:
    cfg = settings
    home = _home_dir(cfg)
    model_base = _model_base_dir(cfg)
    intra, inter = cfg.resolved_threads()
    allowed = _BASE_ENV_ALLOWLIST | _HARDWARE_ENV_ALLOWLIST
    # 仅继承白名单系统变量与硬件可见性变量，不继承远程模型地址、代理和 SDK 覆盖选项。
    env: dict[str, str] = {
        **{k: v for k, v in os.environ.items() if k.upper() in allowed},
        "HOME": str(home),
        "USERPROFILE": str(home),
        "MINERU_HOME": str(home),
        "MINERU_MODEL_BASE_DIR": str(model_base),
        "MINERU_MODEL_SOURCE": "local",
        "MINERU_MODEL_SMALL_BACKEND": cfg.small_backend,
        "MINERU_MODEL_VLM_SERVER_URL": "",
        "MINERU_TELEMETRY_DISABLED": "1",
        "MINERU_LOG_LEVEL": "ERROR",
        "HF_HUB_OFFLINE": "1",
        "HF_HUB_DISABLE_TELEMETRY": "1",
        "MINERU_INTRA_OP_NUM_THREADS": str(intra),
        "MINERU_INTER_OP_NUM_THREADS": str(inter),
        "MINERU_CPU_NUM_THREADS": str(intra),
        "OMP_NUM_THREADS": str(intra),
        "OPENBLAS_NUM_THREADS": str(intra),
    }
    if cfg.device_mode == "auto":
        # auto 模式下不通过环境变量覆盖 onnx_device，使 MinerU 原生集显校准持久化生效。
        cfg_file = _prepare_offline_config(home)
        if cfg_file is not None:
            env["MINERU_CONFIG"] = str(cfg_file)
        else:
            env["MINERU_MODEL_ONNX_DEVICE"] = "auto"
    else:
        env["MINERU_MODEL_ONNX_DEVICE"] = cfg.device_mode
        if cfg.device_mode == "cpu":
            env["MINERU_DEVICE_MODE"] = "cpu"
    return env


def clear_hardware_probe_cache() -> None:
    with _PROBE_CACHE_LOCK:
        _PROBE_CACHE.clear()


def probe_hardware(
    settings: RuntimeSettings = _DEFAULT_SETTINGS, *, use_cache: bool = True
) -> dict[str, Any]:
    """复用 MinerU 内置只读硬件探测与校准记录读取（不加载模型、不触发测速）。"""
    cfg = settings
    python_bin = _python(cfg)
    if not python_bin.is_file() or not WORKER.is_file():
        return {"available": False, "error": f"缺少 MinerU 解析环境: {_env_dir(cfg)}"}
    intra, inter = cfg.resolved_threads()
    cache_key = (
        str(python_bin),
        str(_home_dir(cfg)),
        str(_model_base_dir(cfg)),
        cfg.device_mode,
        cfg.small_backend,
        intra,
        inter,
    )
    now = time.monotonic()
    if use_cache:
        with _PROBE_CACHE_LOCK:
            cached = _PROBE_CACHE.get(cache_key)
            if cached is not None and now - cached[0] < _PROBE_TTL_SECONDS:
                return dict(cached[1])
    try:
        with tempfile.TemporaryDirectory() as td:
            out_path = Path(td) / "hardware.json"
            proc = subprocess.run(
                [python_bin, "-I", "-X", "utf8", WORKER, "--probe-hardware", str(out_path)],
                env=_environment(cfg),
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=15,
                check=False,
            )
            if proc.returncode == 0 and out_path.is_file():
                report = json.loads(out_path.read_text(encoding="utf-8"))
            else:
                report = {
                    "available": False,
                    "error": f"硬件探测进程退出码 {proc.returncode}",
                }
    except (OSError, ValueError, subprocess.TimeoutExpired) as exc:
        report = {"available": False, "error": str(exc)}
    with _PROBE_CACHE_LOCK:
        _PROBE_CACHE[cache_key] = (time.monotonic(), report)
    return dict(report)


def _env_fingerprint(python_bin: Path, env: dict[str, str]) -> str:
    payload = json.dumps(
        {"python": str(python_bin), "worker": str(WORKER), "env": sorted(env.items())},
        ensure_ascii=False,
    ).encode("utf-8")
    return hashlib.sha256(payload).hexdigest()


class _PersistentMineruWorker:
    """常驻可回收解析子进程：消除多文档冷启动与重复模型加载，支持取消强杀与空闲自动释放。"""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._proc: subprocess.Popen | None = None
        self._fingerprint: str | None = None
        self._idle_timer: threading.Timer | None = None

    def _cancel_timer_locked(self) -> None:
        if self._idle_timer is not None:
            self._idle_timer.cancel()
            self._idle_timer = None

    def _schedule_idle_close_locked(self, timeout_sec: int) -> None:
        self._cancel_timer_locked()
        if timeout_sec <= 0 or self._proc is None:
            return
        timer = threading.Timer(timeout_sec, self.close)
        timer.daemon = True
        self._idle_timer = timer
        timer.start()

    def _kill_locked(self) -> None:
        self._cancel_timer_locked()
        proc = self._proc
        self._proc = None
        self._fingerprint = None
        if proc is None:
            return
        try:
            if proc.stdin is not None and not proc.stdin.closed:
                proc.stdin.close()
        except OSError:
            pass
        if proc.poll() is None:
            try:
                proc.wait(timeout=1.5)
            except subprocess.TimeoutExpired:
                proc.kill()
                try:
                    proc.wait(timeout=2.0)
                except subprocess.TimeoutExpired:
                    pass

    def close(self) -> None:
        with self._lock:
            self._kill_locked()

    def _ensure_started_locked(self, python_bin: Path, env: dict[str, str]) -> subprocess.Popen:
        fp = _env_fingerprint(python_bin, env)
        if self._proc is not None and self._proc.poll() is None and self._fingerprint == fp:
            return self._proc
        self._kill_locked()
        self._proc = subprocess.Popen(
            [python_bin, "-I", "-X", "utf8", WORKER, "--serve"],
            env=env,
            stdin=subprocess.PIPE,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        self._fingerprint = fp
        return self._proc

    def run_request(
        self,
        *,
        python_bin: Path,
        env: dict[str, str],
        request: dict[str, Any],
        work_dir: Path,
        deadline: float,
        check_active: Callable[[], None],
        idle_timeout_sec: int,
    ) -> dict[str, Any]:
        with self._lock:
            self._cancel_timer_locked()
            proc = self._ensure_started_locked(python_bin, env)
            done_path = work_dir / "done.json"
            payload = (json.dumps({**request, "work_dir": str(work_dir)}, ensure_ascii=False) + "\n").encode(
                "utf-8"
            )
            try:
                assert proc.stdin is not None
                proc.stdin.write(payload)
                proc.stdin.flush()
            except OSError:
                # 进程可能恰好已退出，重建一次再提交。
                self._kill_locked()
                proc = self._ensure_started_locked(python_bin, env)
                try:
                    assert proc.stdin is not None
                    proc.stdin.write(payload)
                    proc.stdin.flush()
                except OSError as exc:
                    self._kill_locked()
                    raise MineruParseError("无法向 MinerU 工作进程发送请求") from exc

            last_check = time.monotonic()
            try:
                while not done_path.is_file():
                    now = time.monotonic()
                    if now >= deadline:
                        self._kill_locked()
                        raise MineruParseError("MinerU 解析超时")
                    if proc.poll() is not None:
                        code = proc.returncode
                        self._kill_locked()
                        if code == 2:
                            raise MineruUnavailableError("本地 SDK 与清单或离线配置不一致")
                        raise MineruParseError("MinerU 解析进程异常退出，未切换引擎")
                    if now - last_check >= 0.5:
                        check_active()
                        last_check = now
                    time.sleep(0.05)
            except BaseException:
                if not done_path.is_file():
                    self._kill_locked()
                raise

            try:
                status = json.loads(done_path.read_text(encoding="utf-8"))
            except (OSError, ValueError) as exc:
                self._kill_locked()
                raise MineruParseError("MinerU 工作进程响应损坏") from exc

            if not status.get("ok"):
                code = status.get("code", 1)
                if code == 2:
                    self._kill_locked()
                    raise MineruUnavailableError("本地 SDK 与清单或离线配置不一致")
                self._schedule_idle_close_locked(idle_timeout_sec)
                raise MineruParseError("MinerU 解析失败，未切换引擎")

            if idle_timeout_sec > 0:
                self._schedule_idle_close_locked(idle_timeout_sec)
            else:
                self._kill_locked()
            return dict(status.get("runtime") or {})


_WORKER_POOL = _PersistentMineruWorker()


def close_worker() -> None:
    """回收常驻 MinerU 解析进程。"""
    _WORKER_POOL.close()


atexit.register(close_worker)


def _ocr_input(
    source: Path, pages: list[int], directory: Path, check_active: Callable[[], None]
) -> tuple[Path, dict[int, list[int]]]:
    """单独打开源文件，保证原页核查和视觉通道永远使用带章的原件。"""
    hidden = {}
    with PdfAdapter(source) as copy:
        # 多页可能引用同一个签章对象，修改前必须先完成全部选页的清点。
        for number in pages:
            check_active()
            if indexes := copy.seal_annotations(number):
                hidden[number] = indexes
        if not hidden:
            return source, {}
        for number, indexes in hidden.items():
            check_active()
            copy.hide_seal_annotations(number, indexes)
        target = directory / "ocr.pdf"
        copy.save_ocr_copy(target)
        with PdfAdapter(target) as saved:
            if saved.page_count != copy.page_count:
                raise MineruParseError("签章识别副本页数不符")
            # 原文件可能已有隐藏对象，必须确认本次处理的每个签章仍在原序号上。
            for number, indexes in hidden.items():
                check_active()
                if not set(indexes).issubset(saved.seal_annotations(number, hidden=True)):
                    raise MineruParseError("签章识别副本校验失败")
    return target, hidden


def prepare_pdf_ocr_input(
    pdf: Path,
    pages: list[int],
    work_root: Path,
    check_active: Callable[[], None],
) -> tuple[Path, dict[int, list[int]]]:
    """在主线程串行完成 PDF 签章隐藏副本准备，供后续与子进程推理并行执行 PDFium 渲染。"""
    try:
        return _ocr_input(pdf, pages, work_root, check_active)
    except (OSError, ValueError, PdfiumError) as exc:
        raise MineruParseError("无法生成签章识别副本，未切换引擎") from exc


def run_prepared_parse(
    *,
    source: Path | None,
    hidden: dict[int, list[int]],
    frames: dict[int, np.ndarray],
    pages: list[int],
    tier: str,
    work_dir: Path,
    check_active: Callable[[], None],
    source_format: str,
    settings: RuntimeSettings = _DEFAULT_SETTINGS,
) -> MineruParseResult:
    """仅执行子进程 IPC 与结果回读，主进程零 PDFium 调用，可安全在子线程中与渲染并行。"""
    if not pages:
        return MineruParseResult(pages=[], runtime={})
    if tier not in SUPPORTED_TIERS:
        raise MineruUnavailableError(f"不支持的 MinerU 档位: {tier!r}")
    work_dir.mkdir(parents=True, exist_ok=True)
    request = {
        "pages": pages,
        "tier": tier,
        "format": source_format,
        "path": str(source.resolve()) if source else None,
        "pdf": str(source.resolve()) if (source_format == "pdf" and source) else None,
    }
    for number, pixels in frames.items():
        Image.fromarray(pixels).save(work_dir / f"{number}.png")
    check_active()
    per_page_timeout = 240 if tier in VLM_TIERS else 90
    base_timeout = 180 if tier in VLM_TIERS else 120
    runtime_info = _WORKER_POOL.run_request(
        python_bin=_python(settings),
        env=_environment(settings),
        request=request,
        work_dir=work_dir,
        deadline=time.monotonic() + base_timeout + per_page_timeout * len(pages),
        check_active=check_active,
        idle_timeout_sec=settings.worker_idle_timeout_sec,
    )
    try:
        data = json.loads((work_dir / "result.json").read_text(encoding="utf-8"))
        if [p["page"] for p in data] != pages:
            raise MineruParseError("MinerU 返回的物理页与范围不符")
        for unit in data:
            if unit["page"] in hidden:
                unit["ocr_hidden_annotations"] = hidden[unit["page"]]
        return MineruParseResult(pages=data, runtime=runtime_info)
    except (OSError, ValueError, KeyError, TypeError) as exc:
        raise MineruParseError("MinerU 解析结果无效") from exc


def parse_document(
    *,
    pdf: Path | None,
    frames: dict[int, np.ndarray],
    pages: list[int],
    tier: str,
    directory: Path,
    check_active: Callable[[], None],
    source_format: str | None = None,
    settings: RuntimeSettings = _DEFAULT_SETTINGS,
) -> MineruParseResult:
    """标准输入只传请求，SDK 日志不进入协议或任务日志。"""
    if not pages:
        return MineruParseResult(pages=[], runtime={})
    if tier not in SUPPORTED_TIERS:
        raise MineruUnavailableError(f"不支持的 MinerU 档位: {tier!r}")
    fmt = source_format or ("pdf" if pdf is not None else "image")
    with tempfile.TemporaryDirectory(dir=directory) as work:
        work_dir = Path(work)
        if fmt == "pdf" and pdf is not None:
            source, hidden = prepare_pdf_ocr_input(pdf, pages, work_dir, check_active)
        else:
            source, hidden = (pdf, {}) if fmt == "ofd" and pdf is not None else (None, {})
        return run_prepared_parse(
            source=source,
            hidden=hidden,
            frames=frames,
            pages=pages,
            tier=tier,
            work_dir=work_dir / "req",
            check_active=check_active,
            source_format=fmt,
            settings=settings,
        )


_DEFAULT_PARSE_DOCUMENT = parse_document


def physical_text(unit: dict) -> str:
    return "\n".join(
        b["text"] for b in unit["blocks"] if b.get("sub_type") != "seal" and b["text"].strip()
    )


def _seal_overlaps_body(seals: list[dict], body: list[dict]) -> bool:
    """版面框相交仅提示可能有遮挡，不根据颜色或相交范围删改文字。"""
    for seal in seals:
        if not seal.get("bbox"):
            continue
        x, y, right, bottom = seal["bbox"]
        for block in body:
            if not block.get("bbox"):
                continue
            x0, y0, x1, y1 = block["bbox"]
            if max(x, x0) < min(right, x1) and max(y, y0) < min(bottom, y1):
                return True
    return False


def _has_unmapped_image(report, body: list[dict]) -> bool:
    """检查 PDF 原图区域是否至少与一个有文字的版面块相交。"""
    for region in report.regions_needing_ocr:
        if region.kind != "image_needs_ocr":
            continue
        x, y, right, bottom = region.bbox_display
        for block in body:
            if not block.get("bbox"):
                continue
            x0, y0, x1, y1 = block["bbox"]
            if (
                x0 * report.display_width < right
                and x1 * report.display_width > x
                and y0 * report.display_height < bottom
                and y1 * report.display_height > y
            ):
                break
        else:
            return True
    return False


def annotation_review_groups(page_keys: dict[int, tuple[str, str]]) -> dict[int, dict[str, int]]:
    """在单个输入的所选页中找重复组。只向外提供代表页号，不暴露摘要。"""
    groups: dict[int, dict[str, int]] = {}
    for index, field in enumerate(("annotation_layout_page", "annotation_match_page")):
        by_key: dict[str, list[int]] = {}
        for number, keys in page_keys.items():
            by_key.setdefault(keys[index], []).append(number)
        for members in by_key.values():
            if len(members) < 2:
                continue
            first = min(members)
            for number in members:
                groups.setdefault(number, {})[field] = first
    return groups


def _pdf_visibility_gaps(report) -> list[str]:
    reasons = []
    if report.annot_count:
        items = report.annotations
        kinds = {a.kind for a in items}
        if "signature" in kinds:
            reasons.append("MINERU_PDF_SIGNATURE_REVIEW")
        if "stamp" in kinds:
            reasons.append("MINERU_PDF_STAMP_REVIEW")
        if "form" in kinds:
            reasons.append("MINERU_PDF_FORM_REVIEW")
        if len(items) != report.annot_count or kinds - {"signature", "stamp", "form", "link"}:
            reasons.append("MINERU_PDF_ANNOTATION_REVIEW")
        if report.has_unverified_link or (
            kinds == {"link"} and report.annotation_pixels_changed is not False
        ):
            reasons.append("MINERU_PDF_LINK_REVIEW")
    if report.invisible_text_objects:
        reasons.append("MINERU_PDF_INVISIBLE_TEXT_REVIEW")
    if report.garbled_char_count:
        reasons.append("MINERU_PDF_GARBLED_TEXT_REVIEW")
    return reasons


def coverage_gaps(blocks: list[dict], pixels: np.ndarray | None, report=None) -> list[str]:
    reasons = []
    seals = [b for b in blocks if b.get("sub_type") == "seal"]
    readable = [b for b in blocks if b.get("sub_type") != "seal" and b["text"].strip()]
    body = [b for b in readable if b["type"] not in AUXILIARY]
    if not body and any(b["text"].strip() for b in seals):
        reasons.append("MINERU_SEAL_ONLY")
    elif not body and (
        report and report.native_text.strip() or pixels is not None and has_visible_content(pixels)
    ):
        reasons.append("MINERU_NO_BODY_WITH_VISIBLE_CONTENT")
    if any(b["type"] == "table_body" and not b["text"].strip() for b in blocks):
        reasons.append("MINERU_UNREADABLE_TABLE")
    if any(b.get("table_grid_review") for b in blocks):
        reasons.append("MINERU_TABLE_GRID_REVIEW")
    if any(b.get("ocr_lines") for b in blocks):
        reasons.append("MINERU_IMAGE_OCR_REVIEW")
    if any(
        b["type"] in {"image_body", "chart_body", "equation"}
        and b.get("sub_type") != "seal"
        and not b["text"].strip()
        for b in blocks
    ):
        reasons.append("MINERU_UNREADABLE_REGION")
    if any(not b["text"].strip() for b in seals):
        reasons.append("MINERU_SEAL_REVIEW")
    if _seal_overlaps_body(seals, body):
        reasons.append("MINERU_SEAL_OVERLAP_REVIEW")
    if report:
        reasons.extend(_pdf_visibility_gaps(report))
        if body and _has_unmapped_image(report, body):
            reasons.append("MINERU_UNMAPPED_IMAGE")
        native = "".join(report.native_text.split())
        extracted = "".join("".join(b["text"].split()) for b in readable)
        if body and len(extracted) < 0.9 * len(native):
            reasons.append("MINERU_TEXT_COVERAGE_REVIEW")
    return reasons


def coverage_gap(blocks: list[dict], pixels: np.ndarray | None, report=None) -> str | None:
    reasons = coverage_gaps(blocks, pixels, report)
    return reasons[0] if reasons else None


def _region(block: dict, width: float, height: float) -> dict:
    path = ".".join(map(str, [block["index"], *block["path"]]))
    region = {"logical_path": f"mineru/{block['type']}/{path}"}
    if block.get("bbox"):
        x, y, right, bottom = block["bbox"]
        if 0 <= x < right <= 1 and 0 <= y < bottom <= 1:
            region.update(
                polygon=[
                    [x * width, y * height],
                    [right * width, y * height],
                    [right * width, bottom * height],
                    [x * width, bottom * height],
                ]
            )
    return region


def build_document(
    units: list[dict],
    *,
    separate_hf: bool,
    is_pdf: bool,
) -> tuple[StitchedDocument, set[int]]:
    """消费官方续接计划。无法唯一溯源的记录按原页分段并待核。"""
    parts, paragraphs, headers, spans, regions, barriers = [], [], [], [], [], []
    uncertain = set()
    tables = {}
    table_groups: list[list[int]] = []
    review_tables: set[int] = set()
    cursor = 0
    previous = None
    table = None
    for unit in units:
        page = unit["page"]
        start_page = cursor
        for block in unit["blocks"]:
            if block.get("sub_type") == "seal":
                continue
            text = block["text"].strip()
            if not text:
                continue
            kind = block["type"]
            region = _region(block, unit["display_width"], unit["display_height"])
            if separate_hf and kind in AUXILIARY:
                headers.append(HeaderFooterItem(page, kind, text, region))
                continue

            join = block.get("join")
            cells = None
            if kind == "table_body":
                linked = (
                    is_pdf
                    and table is not None
                    and table[0] + 1 == page
                    and block.get("table_prev") == table
                )
                if (block["continues_prev"] or block.get("table_prev")) and not linked:
                    uncertain.add(page)
                    cells = ()
                else:
                    cells = physical_cells(block)
                if not linked:
                    table_groups.append([])
                if block.get("table_grid_review") and not block.get("table_repeated_header_rows"):
                    review_tables.add(len(paragraphs))
                table_groups[-1].append(len(paragraphs))
                table = [page, block["index"]]
            elif (
                block["continues_prev"]
                and block["root"] in {"text", "ref_text", "list"}
                and not join
            ):
                uncertain.add(page)

            if cursor and cursor == start_page and (not is_pdf or page != spans[-1][0] + 1):
                barriers.append((cursor, cursor + 1))
            if (
                join
                and is_pdf
                and previous
                and previous == join["prev"]
                and page - previous[0] in (0, 1)
            ):
                prev_text, start, _, first = paragraphs[-1]
                old = parts[-1]
                if join["separator"] not in ("", " ") or (join["trim"] and not old.endswith("-")):
                    raise MineruParseError("续文来源不一致")
                prefix = (old[:-1] if join["trim"] else old) + join["separator"]
                delta = len(prefix) - len(old)
                parts[-1] = prefix
                cursor += delta
                if delta < 0:
                    regions[-1] = (*regions[-1][:2], cursor, regions[-1][3])
                    spans[-1] = (*spans[-1][:2], cursor)
                parts.append(text)
                paragraphs[-1] = (
                    prev_text[: -len(old)] + prefix + text,
                    start,
                    cursor + len(text),
                    first,
                )
            else:
                if join:
                    uncertain.add(page)
                if parts:
                    parts.append("\n")
                    cursor += 1
                parts.append(text)
                paragraphs.append((text, cursor, cursor + len(text), page))
            if cells is not None:
                tables[cursor] = cells
            previous = [page, block["index"]]
            regions.append((page, cursor, cursor + len(text), region))
            cursor += len(text)
            if spans and spans[-1][0] == page:
                spans[-1] = (page, spans[-1][1], cursor)
            else:
                spans.append((page, regions[-1][1], cursor))
    return StitchedDocument(
        "".join(parts),
        paragraphs,
        headers,
        spans,
        regions,
        barriers,
        physical_pages=tuple(unit["page"] for unit in units) if is_pdf else (),
        tables=tables,
        # 空白续页不会生成段落，不能把剩下的待核片段当成完整单页表重排。
        table_groups=[group for group in table_groups if review_tables.isdisjoint(group)],
    ), uncertain
