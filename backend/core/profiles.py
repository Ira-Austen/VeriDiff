"""Declarative YAML profile schema, strict parser, and mode constraint validator (§1.4)."""

from __future__ import annotations

from pathlib import Path
from typing import Any, Literal

import yaml
from pydantic import BaseModel, ConfigDict, Field, model_validator

PROFILES_DIR = Path(__file__).resolve().parents[2] / "profiles"


class ProfileValidationError(ValueError):
    """Raised when a profile YAML violates syntax, schema, or mode invariants (§1.4)."""


class _StrictUniqueKeySafeLoader(yaml.SafeLoader):
    """YAML SafeLoader that rejects duplicate mapping keys and arbitrary tags."""


def _construct_mapping_no_duplicates(loader: yaml.SafeLoader, node: yaml.Node, deep: bool = False) -> dict[Any, Any]:
    mapping: dict[Any, Any] = {}
    for key_node, value_node in node.value:
        key = loader.construct_object(key_node, deep=deep)
        if key in mapping:
            raise ProfileValidationError(f"Duplicate YAML key detected: {key!r}")
        mapping[key] = loader.construct_object(value_node, deep=deep)
    return mapping


_StrictUniqueKeySafeLoader.add_constructor(
    yaml.resolver.BaseResolver.DEFAULT_MAPPING_TAG,
    _construct_mapping_no_duplicates,
)


class DocxProfileConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    selected_view: Literal["original", "accepted"] = "accepted"
    preserve_both_views: bool = True


class OcrProfileConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    engine: Literal["mineru"] = "mineru"
    enabled: bool = True
    tier: Literal["auto", "flash", "basic", "standard", "advanced"] = "auto"
    reuse: Literal["exact_input_only"] = "exact_input_only"
    verify_regions: bool = True
    native_fast_path: Literal["auto", "off"] = "auto"
    smart_tier_upgrade: Literal["auto", "basic", "standard", "advanced", "off"] = "auto"
    vlm_upgrade_max_pages: int = Field(default=12, ge=0, le=500)


class MatchingProfileConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    decision_view: Literal["original"] = "original"
    header_footer_channel: Literal["separate", "inline_tagged"] = "separate"
    detect_moves: bool = True
    diff_inside_moves: bool = True
    template_exclusion: bool = False
    high_frequency_policy: Literal["keep", "downweight"] = "downweight"
    min_match_chars: int = Field(default=25, ge=5, le=500)


class VisualProfileConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    candidate_algorithm: Literal["pdq256_dihedral", "pdq256", "dct64", "none"] = "pdq256_dihedral"
    pdq_distance_threshold: int = Field(default=16, ge=0, le=128)
    verify_aligned_pages: bool = False


class OptionalProfileConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    semantic: bool = False
    deep_table: bool = False
    layout: bool = False
    metadata: bool = False


class ProfileSpec(BaseModel):
    """Canonical declarative profile specification (§1.4)."""

    model_config = ConfigDict(extra="forbid")

    schema_version: Literal[1] = 1
    profile_id: str = Field(min_length=1, max_length=64, pattern=r"^[a-z0-9_]+$")
    compare_mode: Literal[
        "all_to_all", "one_to_many", "pair_diff", "folder_pair_diff", "corpus_search"
    ]
    quality_tier: Literal["fast_similarity", "strict_audit"] = "fast_similarity"
    required_channels: list[
        Literal["text", "header_footer", "critical_fields", "visual", "semantic", "table", "metadata"]
    ] = Field(min_length=1)
    exclude_phrases: list[str] = Field(default_factory=list)
    docx: DocxProfileConfig = Field(default_factory=DocxProfileConfig)
    ocr: OcrProfileConfig = Field(default_factory=OcrProfileConfig)
    matching: MatchingProfileConfig = Field(default_factory=MatchingProfileConfig)
    visual: VisualProfileConfig = Field(default_factory=VisualProfileConfig)
    optional: OptionalProfileConfig = Field(default_factory=OptionalProfileConfig)

    @model_validator(mode="after")
    def enforce_mode_invariants(self) -> ProfileSpec:
        """Mode constraints take precedence over profile settings (§1.4)."""
        if self.compare_mode in ("pair_diff", "folder_pair_diff"):
            if self.matching.template_exclusion:
                raise ProfileValidationError(
                    f"compare_mode={self.compare_mode!r} forbids template_exclusion=true (§1.4)"
                )
            if self.matching.high_frequency_policy != "keep":
                raise ProfileValidationError(
                    f"compare_mode={self.compare_mode!r} requires high_frequency_policy='keep' (§1.4)"
                )
            if self.matching.decision_view != "original":
                raise ProfileValidationError(
                    f"compare_mode={self.compare_mode!r} requires decision_view='original'"
                )
        if len(set(self.required_channels)) != len(self.required_channels):
            raise ProfileValidationError("Duplicate entries in required_channels are forbidden")
        if not self.ocr.enabled and any(
            ch in {"text", "critical_fields", "header_footer"} for ch in self.required_channels
        ):
            raise ProfileValidationError("启用正文、关键字段或页眉页脚通道时必须启用本地 MinerU 解析")
        return self


def parse_profile_yaml(yaml_text: str) -> ProfileSpec:
    """Parse and strictly validate a declarative profile YAML document."""
    try:
        raw = yaml.load(yaml_text, Loader=_StrictUniqueKeySafeLoader)
    except ProfileValidationError:
        raise
    except yaml.YAMLError as exc:
        raise ProfileValidationError(f"Invalid or unsafe YAML: {exc}") from exc

    if not isinstance(raw, dict):
        raise ProfileValidationError("Profile YAML root must be a mapping")
    try:
        return ProfileSpec.model_validate(raw)
    except Exception as exc:
        raise ProfileValidationError(f"Profile schema validation failed: {exc}") from exc


def load_builtin_profiles(profiles_dir: Path | None = None) -> dict[str, ProfileSpec]:
    target = profiles_dir or PROFILES_DIR
    loaded: dict[str, ProfileSpec] = {}
    for path in sorted(target.glob("*.yaml")):
        spec = parse_profile_yaml(path.read_text(encoding="utf-8"))
        loaded[spec.profile_id] = spec
    return loaded
