"""统一运行时与模型路径配置管理：支持默认值、YAML、本地持久化设置与环境变量覆盖。"""

from __future__ import annotations

import json
import math
import os
import tempfile
from dataclasses import asdict, dataclass, replace
from pathlib import Path
from threading import RLock
from typing import Any, Literal

DeviceMode = Literal["auto", "cpu", "gpu"]
SmallBackend = Literal["auto", "onnx", "torch"]

VALID_DEVICE_MODES = frozenset({"auto", "cpu", "gpu"})
VALID_SMALL_BACKENDS = frozenset({"auto", "onnx", "torch"})
MINERU_REPO_DIR_NAMES = frozenset({"MinerU-4_models_onnx", "MinerU-4_models_torch"})

ENV_FIELD_MAP: dict[str, str] = {
    "models_root": "VERIDIFF_MODELS_ROOT",
    "mineru_model_dir": "VERIDIFF_MINERU_MODEL_DIR",
    "mineru_home_dir": "VERIDIFF_MINERU_HOME_DIR",
    "mineru_env_dir": "VERIDIFF_MINERU_ENV_DIR",
    "verify_manifest": "VERIDIFF_VERIFY_MANIFEST",
    "device_mode": "VERIDIFF_DEVICE",
    "small_backend": "VERIDIFF_SMALL_BACKEND",
    "intra_op_threads": "VERIDIFF_INTRA_OP_THREADS",
    "inter_op_threads": "VERIDIFF_INTER_OP_THREADS",
    "worker_idle_timeout_sec": "VERIDIFF_WORKER_IDLE_TIMEOUT_SEC",
}

ALL_SETTING_FIELDS = tuple(ENV_FIELD_MAP.keys())


def effective_cpu_count() -> int:
    """获取当前进程可用的有效 CPU 核数（兼顾进程亲和性与 Linux cgroup 配额）。"""
    count = os.cpu_count() or 1
    if hasattr(os, "sched_getaffinity"):
        try:
            count = min(count, len(os.sched_getaffinity(0)) or 1)
        except OSError:
            pass
    for quota_path, period_path in (
        ("/sys/fs/cgroup/cpu.max", None),
        ("/sys/fs/cgroup/cpu/cpu.cfs_quota_us", "/sys/fs/cgroup/cpu/cpu.cfs_period_us"),
    ):
        try:
            values = Path(quota_path).read_text(encoding="utf-8").split()
            quota = int(values[0])
            period = int(Path(period_path).read_text(encoding="utf-8")) if period_path else int(values[1])
            if quota > 0 and period > 0:
                count = min(count, max(1, math.ceil(quota / period)))
        except (OSError, ValueError, IndexError):
            continue
    return max(1, count)


def _clean_optional_path(value: Any, *, field_name: str) -> str | None:
    if value is None:
        return None
    if isinstance(value, Path):
        text = str(value).strip()
    elif isinstance(value, str):
        text = value.strip()
    else:
        raise TypeError(f"{field_name} 必须是路径字符串或 null")
    if not text:
        return None
    if "\x00" in text:
        raise ValueError(f"{field_name} 包含非法空字符")
    return text


def _parse_bool(value: Any, *, field_name: str) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        lowered = value.strip().lower()
        if lowered in {"1", "true", "yes", "on"}:
            return True
        if lowered in {"0", "false", "no", "off"}:
            return False
    if isinstance(value, int) and value in (0, 1):
        return bool(value)
    raise ValueError(f"{field_name} 必须是布尔值")


def _parse_non_negative_int(value: Any, *, field_name: str, maximum: int) -> int:
    if isinstance(value, bool):
        raise TypeError(f"{field_name} 必须是整数")
    try:
        parsed = int(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{field_name} 必须是整数") from exc
    if not 0 <= parsed <= maximum:
        raise ValueError(f"{field_name} 必须在 0 至 {maximum} 之间")
    return parsed


def normalize_mineru_model_base_dir(configured: str | Path) -> Path:
    """规范化自定义 MinerU 模型根目录；兼容直接指向 MinerU-4_models_* 子目录的写法。"""
    resolved = Path(configured).expanduser().resolve()
    if resolved.name in MINERU_REPO_DIR_NAMES:
        return resolved.parent
    return resolved


@dataclass(frozen=True)
class RuntimeSettings:
    """离线模型路径与硬件推理调度配置。"""

    models_root: str | None = None
    mineru_model_dir: str | None = None
    mineru_home_dir: str | None = None
    mineru_env_dir: str | None = None
    verify_manifest: bool = True
    device_mode: DeviceMode = "auto"
    small_backend: SmallBackend = "auto"
    intra_op_threads: int = 0
    inter_op_threads: int = 1
    worker_idle_timeout_sec: int = 300

    def __post_init__(self) -> None:
        if self.device_mode not in VALID_DEVICE_MODES:
            raise ValueError(
                f"device_mode 仅支持 {', '.join(sorted(VALID_DEVICE_MODES))}，收到 {self.device_mode!r}"
            )
        if self.small_backend not in VALID_SMALL_BACKENDS:
            raise ValueError(
                f"small_backend 仅支持 {', '.join(sorted(VALID_SMALL_BACKENDS))}，收到 {self.small_backend!r}"
            )
        if not 0 <= self.intra_op_threads <= 128:
            raise ValueError("intra_op_threads 必须在 0 至 128 之间")
        if not 0 <= self.inter_op_threads <= 32:
            raise ValueError("inter_op_threads 必须在 0 至 32 之间")
        if not 0 <= self.worker_idle_timeout_sec <= 86400:
            raise ValueError("worker_idle_timeout_sec 必须在 0 至 86400 之间")

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    def resolved_threads(self) -> tuple[int, int]:
        """计算实际生效的 ONNX intra_op / inter_op 线程数（0 表示按核数和硬件模式自动选择）。"""
        cores = effective_cpu_count()
        if self.intra_op_threads > 0:
            intra = self.intra_op_threads
        elif self.device_mode == "gpu":
            intra = min(4, max(2, cores // 2)) if cores >= 2 else 1
        else:
            intra = min(8, max(2, cores // 2 if cores >= 8 else cores)) if cores >= 2 else 1
        inter = self.inter_op_threads if self.inter_op_threads > 0 else 1
        return intra, inter


def validate_setting_patch(raw: dict[str, Any]) -> dict[str, Any]:
    """校验并归一化配置补丁，仅允许声明字段。"""
    if not isinstance(raw, dict):
        raise TypeError("运行时设置必须是 JSON 对象")
    unknown = set(raw) - set(ALL_SETTING_FIELDS)
    if unknown:
        raise ValueError(f"包含未知设置字段: {', '.join(sorted(unknown))}")
    cleaned: dict[str, Any] = {}
    for key in ("models_root", "mineru_model_dir", "mineru_home_dir", "mineru_env_dir"):
        if key in raw:
            cleaned[key] = _clean_optional_path(raw[key], field_name=key)
    if "verify_manifest" in raw:
        cleaned["verify_manifest"] = _parse_bool(raw["verify_manifest"], field_name="verify_manifest")
    if "device_mode" in raw:
        mode = str(raw["device_mode"]).strip().lower()
        if mode not in VALID_DEVICE_MODES:
            raise ValueError(f"device_mode 仅支持 auto、cpu、gpu，收到 {raw['device_mode']!r}")
        cleaned["device_mode"] = mode
    if "small_backend" in raw:
        backend = str(raw["small_backend"]).strip().lower()
        if backend not in VALID_SMALL_BACKENDS:
            raise ValueError(f"small_backend 仅支持 auto、onnx、torch，收到 {raw['small_backend']!r}")
        cleaned["small_backend"] = backend
    if "intra_op_threads" in raw:
        cleaned["intra_op_threads"] = _parse_non_negative_int(
            raw["intra_op_threads"], field_name="intra_op_threads", maximum=128
        )
    if "inter_op_threads" in raw:
        cleaned["inter_op_threads"] = _parse_non_negative_int(
            raw["inter_op_threads"], field_name="inter_op_threads", maximum=32
        )
    if "worker_idle_timeout_sec" in raw:
        cleaned["worker_idle_timeout_sec"] = _parse_non_negative_int(
            raw["worker_idle_timeout_sec"], field_name="worker_idle_timeout_sec", maximum=86400
        )
    return cleaned


def extract_yaml_overrides(config: dict[str, Any]) -> dict[str, Any]:
    """从 YAML 顶层配置提取 models/device 字段为统一补丁。"""
    models = config.get("models") or {}
    device = config.get("device") or {}
    if not isinstance(models, dict) or not isinstance(device, dict):
        raise TypeError("models 与 device 配置节必须是映射对象")
    raw: dict[str, Any] = {}
    if "root_dir" in models:
        raw["models_root"] = models["root_dir"]
    for key in ("mineru_model_dir", "mineru_home_dir", "mineru_env_dir", "verify_manifest"):
        if key in models:
            raw[key] = models[key]
    if "mode" in device:
        raw["device_mode"] = device["mode"]
    for key in ("small_backend", "intra_op_threads", "inter_op_threads", "worker_idle_timeout_sec"):
        if key in device:
            raw[key] = device[key]
    return validate_setting_patch(raw)


def extract_env_overrides(environ: dict[str, str] | None = None) -> dict[str, Any]:
    """读取 VERIDIFF_* 环境变量覆盖项。"""
    env = os.environ if environ is None else environ
    raw: dict[str, Any] = {}
    for field_name, env_name in ENV_FIELD_MAP.items():
        value = env.get(env_name)
        if value is not None and value.strip() != "":
            raw[field_name] = value
    return validate_setting_patch(raw)


class RuntimeSettingsStore:
    """线程安全的运行时设置管理器，负责合并优先级和本地原子持久化。"""

    def __init__(
        self,
        *,
        config_overrides: dict[str, Any] | None = None,
        env_overrides: dict[str, Any] | None = None,
        persistence_path: Path | None = None,
    ) -> None:
        self._lock = RLock()
        self._config_overrides = validate_setting_patch(config_overrides or {})
        self._env_overrides = validate_setting_patch(env_overrides or {})
        self._persistence_path = persistence_path
        self._runtime_overrides: dict[str, Any] = {}
        self._load_persisted()

    def _load_persisted(self) -> None:
        if self._persistence_path is None or not self._persistence_path.is_file():
            return
        try:
            raw = json.loads(self._persistence_path.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                self._runtime_overrides = validate_setting_patch(raw)
        except (OSError, ValueError, TypeError):
            self._runtime_overrides = {}

    def _merge(
        self,
        runtime_overrides: dict[str, Any],
        *,
        include_env: bool = True,
    ) -> tuple[RuntimeSettings, dict[str, str]]:
        merged = RuntimeSettings().to_dict()
        sources = dict.fromkeys(ALL_SETTING_FIELDS, "default")
        for key, value in self._config_overrides.items():
            merged[key] = value
            sources[key] = "config"
        for key, value in runtime_overrides.items():
            merged[key] = value
            sources[key] = "runtime"
        if include_env:
            for key, value in self._env_overrides.items():
                merged[key] = value
                sources[key] = "env"
        return RuntimeSettings(**merged), sources

    def current(self) -> RuntimeSettings:
        with self._lock:
            settings, _ = self._merge(self._runtime_overrides)
            return settings

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            settings, sources = self._merge(self._runtime_overrides)
            intra, inter = settings.resolved_threads()
            return {
                "settings": settings.to_dict(),
                "sources": sources,
                "locked_fields": sorted(self._env_overrides.keys()),
                "effective_threads": {"intra_op_threads": intra, "inter_op_threads": inter},
                "effective_cpu_count": effective_cpu_count(),
            }

    def preview(self, patch: dict[str, Any]) -> RuntimeSettings:
        cleaned = validate_setting_patch(patch)
        with self._lock:
            base = self.current()
            return replace(base, **cleaned)

    def update(self, patch: dict[str, Any]) -> RuntimeSettings:
        cleaned = validate_setting_patch(patch)
        with self._lock:
            locked = sorted(set(cleaned).intersection(self._env_overrides))
            if locked:
                env_names = ", ".join(ENV_FIELD_MAP[k] for k in locked)
                raise ValueError(f"以下字段已被环境变量锁定，无法在运行时修改: {env_names}")
            updated_overrides = {**self._runtime_overrides, **cleaned}
            settings, _ = self._merge(updated_overrides)
            if self._persistence_path is not None:
                self._persistence_path.parent.mkdir(parents=True, exist_ok=True)
                fd, tmp_name = tempfile.mkstemp(
                    prefix=".runtime_settings.", suffix=".tmp", dir=self._persistence_path.parent
                )
                try:
                    with os.fdopen(fd, "w", encoding="utf-8") as stream:
                        json.dump(updated_overrides, stream, ensure_ascii=False, indent=2)
                    os.replace(tmp_name, self._persistence_path)
                finally:
                    if os.path.exists(tmp_name):
                        os.unlink(tmp_name)
            self._runtime_overrides = updated_overrides
            return settings

    def resolved_models_root(self, default_root: Path) -> Path:
        configured = self.current().models_root
        return Path(configured).expanduser().resolve() if configured else default_root
