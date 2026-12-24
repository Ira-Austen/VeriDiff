"""Optional isolated extension registry enforcing offline availability & licensing boundaries (§3.5 & §7.3)."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any

# Explicitly excluded from product development & delivery due to license terms (§7.3 [13])
EXCLUDED_MODEL_IDS = frozenset({"MobileCLIP2-S0", "mobileclip2-s0"})


class MissingRequiredExtensionError(ValueError):
    """Raised when a job marks an unavailable optional channel as required (§3.5)."""


class ExcludedLicenseModelError(PermissionError):
    """Raised if code attempts to load a license-excluded model such as MobileCLIP2-S0 (§7.3)."""


@dataclass(frozen=True)
class ExtensionStatus:
    name: str
    channel: str
    available: bool
    reason: str | None
    telemetry_disabled: bool = True

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "channel": self.channel,
            "available": self.available,
            "reason": self.reason,
            "telemetry_disabled": self.telemetry_disabled,
        }


def assert_model_allowed(model_id: str) -> None:
    if model_id in EXCLUDED_MODEL_IDS or model_id.lower() in EXCLUDED_MODEL_IDS:
        raise ExcludedLicenseModelError(
            f"Model {model_id!r} is explicitly excluded from product delivery pending license clearance (§7.3)"
        )


def probe_optional_extensions(models_root: Path | None = None) -> dict[str, ExtensionStatus]:
    """探测独立比对通道，PDF 和图片解析能力由适配器另行报告。"""
    root = models_root or (Path(__file__).resolve().parents[2] / "models")

    # 1. Semantic embedding model (offline local directory required)
    sem_dir = root / "semantic"
    sem_ok = sem_dir.is_dir() and any(sem_dir.iterdir())
    # 2. Layout detector (e.g. DocLayout-YOLO local weights)
    lay_dir = root / "layout"
    lay_ok = lay_dir.is_dir() and any(lay_dir.iterdir())

    return {
        "semantic": ExtensionStatus(
            name="semantic_embedding",
            channel="semantic",
            available=sem_ok,
            reason="AVAILABLE_LOCAL" if sem_ok else "OPTIONAL_MODEL_NOT_INSTALLED",
        ),
        "layout": ExtensionStatus(
            name="doc_layout",
            channel="layout",
            available=lay_ok,
            reason="AVAILABLE_LOCAL" if lay_ok else "OPTIONAL_MODEL_NOT_INSTALLED",
        ),
        "table": ExtensionStatus(
            name="table_cell_diff",
            channel="table",
            available=True,
            reason=None,
            telemetry_disabled=True,
        ),
    }


def validate_required_extensions(
    required_channels: list[str], *, models_root: Path | None = None
) -> None:
    """Reject job launch upfront if any required_channel relies on a missing optional extension (§3.5)."""
    ext_map = probe_optional_extensions(models_root=models_root)
    missing: list[str] = []
    for ch in required_channels:
        if ch in ext_map and not ext_map[ch].available:
            missing.append(f"{ch}:{ext_map[ch].reason}")
    if missing:
        raise MissingRequiredExtensionError(
            "Required optional channels are unavailable offline: " + ", ".join(missing)
        )
