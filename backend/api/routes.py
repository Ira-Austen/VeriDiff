"""FastAPI v1 REST & SSE routes enforcing project authorization, idempotency, If-Match, and offline exports (§6.1)."""

from __future__ import annotations

import base64
import hashlib
import json
import sqlite3
import uuid
from contextlib import nullcontext
from datetime import UTC, datetime, timedelta
from pathlib import Path
from threading import Lock
from typing import Any, Literal

from fastapi import APIRouter, Header, HTTPException, Query, Request, Response
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field

from backend import __version__
from backend.adapters import mineru_adapter as mineru
from backend.adapters.pdf_adapter import PdfAdapter
from backend.core.cleanup import create_cleanup_plan, execute_cleanup_plan
from backend.core.corpora import (
    CorpusAuthError,
    create_corpus,
    grant_corpus_member,
    list_corpus_versions,
    load_corpus_version_entries,
    publish_corpus_version,
    require_corpus_cap,
    revoke_corpus_member,
    revoke_corpus_version,
    verify_corpus_version_access,
)
from backend.core.pairings import (
    FolderCompareRules,
    build_folder_sync_manifest,
    compute_pairing_proposal,
    load_folder_files,
    persist_pairings,
    render_sync_manifest_csv,
    render_sync_manifest_markdown,
)
from backend.core.profiles import (
    ProfileSpec,
    ProfileValidationError,
    load_builtin_profiles,
    parse_profile_yaml,
)
from backend.core.runner import JobRunner
from backend.core.visual_checks import VisualPage, read_pixels
from backend.optional.extensions import (
    MissingRequiredExtensionError,
    probe_optional_extensions,
    validate_required_extensions,
)
from backend.pipeline.table_compare import TableSheetGrid, compare_table_sheets
from backend.pipeline.visual import build_registered_visual_overlay, build_visual_diff_overlay
from backend.report.docx_exporter import render_docx_evidence_report
from backend.report.exporters import (
    EXPORT_TEMPLATE_VERSION,
    ExportRedactionPolicy,
    build_export_snapshot,
    render_csv_report,
    render_json_report,
    render_lazy_html_report,
)
from backend.report.redline_exporter import RedlineUnsupportedError, generate_redline_docx
from backend.storage.artifacts import ArtifactStore
from backend.storage.db import DatabaseManager, assert_safe_sqlite_version, utc_now_iso
from backend.storage.writer import (
    ReviewVersionConflictError,
    SingleWriter,
    canonical_json,
    new_id,
    sha256_canonical,
)

ALL_CAPABILITIES = [
    "read",
    "edit",
    "execute",
    "review",
    "export",
    "reveal_text",
    "reveal_metadata",
    "admin",
    "cleanup",
]


def _api_error(
    status_code: int,
    code: str,
    message: str,
    *,
    retryable: bool = False,
    field_path: str | None = None,
) -> HTTPException:
    return HTTPException(
        status_code=status_code,
        detail={
            "code": code,
            "message": message,
            "request_id": f"req_{uuid.uuid4().hex[:12]}",
            "retryable": retryable,
            "field_path": field_path,
        },
    )


class RuntimeSettingsPatchBody(BaseModel):
    models_root: str | None = None
    mineru_model_dir: str | None = None
    mineru_home_dir: str | None = None
    mineru_env_dir: str | None = None
    verify_manifest: bool | None = None
    device_mode: Literal["auto", "cpu", "gpu"] | None = None
    small_backend: Literal["auto", "onnx", "torch"] | None = None
    intra_op_threads: int | None = Field(default=None, ge=0, le=128)
    inter_op_threads: int | None = Field(default=None, ge=0, le=32)
    worker_idle_timeout_sec: int | None = Field(default=None, ge=0, le=86400)


class ProjectCreateBody(BaseModel):
    name: str = Field(min_length=1, max_length=200)
    description: str = ""
    retention_days: int = Field(default=90, ge=1, le=3650)


class ProfileSubmitBody(BaseModel):
    yaml_text: str


class MemberGrantBody(BaseModel):
    capabilities: list[str]
    expires_at: str | None = None


class UploadCreateBody(BaseModel):
    filename: str
    original_relpath: str | None = None
    role: str = "target"
    folder_group: str | None = None
    total_bytes: int = Field(ge=0)
    chunk_size: int = Field(default=5 * 1024 * 1024, ge=1)
    expected_sha256: str | None = None


class FilePatchBody(BaseModel):
    role: str | None = None
    folder_group: str | None = None
    default_scope: dict[str, Any] | None = None


class JobInputItem(BaseModel):
    project_file_id: str
    role: str
    scope: dict[str, Any] = Field(default_factory=dict)
    selected_view: Literal["accepted", "original", "default"] = "default"


class PairingConfirmItem(BaseModel):
    old_file_id: str
    new_file_id: str


class FolderRulesBody(BaseModel):
    include_globs: list[str] = Field(default_factory=list)
    exclude_globs: list[str] = Field(default_factory=list)
    include_extensions: list[str] = Field(default_factory=list)
    exclude_extensions: list[str] = Field(default_factory=list)
    min_bytes: int | None = Field(default=None, ge=0)
    max_bytes: int | None = Field(default=None, ge=0)
    ignore_hidden_files: bool = False
    case_insensitive_paths: bool = False
    detect_cross_dir_moves: bool = True
    detect_similar_renames: bool = True
    rename_similarity_threshold: float = Field(default=0.72, ge=0.35, le=0.99)
    auto_confirm_exact_moves: bool = False

    def to_rules(self) -> FolderCompareRules:
        return FolderCompareRules.from_dict(self.model_dump())


class PairingRequestBody(BaseModel):
    action: str = "preview"  # "preview" | "confirm"
    confirmed_pairs: list[PairingConfirmItem] = Field(default_factory=list)
    rules: FolderRulesBody | None = None


class SyncManifestRequestBody(BaseModel):
    direction: Literal["mirror_old_to_new", "mirror_new_to_old", "audit_diff_only"] = "mirror_old_to_new"
    format: Literal["json", "csv", "markdown"] = "json"
    confirmed_pairs: list[PairingConfirmItem] = Field(default_factory=list)
    rules: FolderRulesBody | None = None


class JobCreateBody(BaseModel):
    compare_mode: str
    profile_id: str
    profile_version: int = Field(default=1, ge=1)
    quality_tier: str | None = None
    inputs: list[JobInputItem] = Field(min_length=1)
    required_channels: list[str] = Field(min_length=1)
    pairing_version: int | None = None
    corpus_version_id: str | None = None
    overrides: dict[str, Any] = Field(default_factory=dict)
    execute_sync: bool = True


class CorpusCreateBody(BaseModel):
    name: str = Field(min_length=1, max_length=200)
    description: str = ""
    retention_days: int = Field(default=365, ge=1, le=3650)


class CorpusVersionPublishBody(BaseModel):
    source_project_id: str
    project_file_ids: list[str] = Field(min_length=1)
    source_license_ref: str = "INTERNAL_ARCHIVED"


class ReviewPatchBody(BaseModel):
    review_status: str
    comment: str = ""


class RecalculateBody(BaseModel):
    dry_run: bool = True
    config_diff: dict[str, Any] = Field(default_factory=dict)


class ExportCreateBody(BaseModel):
    format: str  # "html" | "json" | "csv" | "docx" | "redline_docx"
    reveal_text: bool = True
    reveal_metadata: bool = True
    reveal_comments: bool = True
    reveal_images: bool = True
    redaction: dict[str, bool] | None = None

    def to_redaction_policy(self) -> ExportRedactionPolicy:
        r = self.redaction or {}

        def _pick(flat_val: bool, *keys: str) -> bool:
            for k in keys:
                if k in r:
                    return bool(r[k])
            return flat_val

        return ExportRedactionPolicy(
            reveal_text=_pick(self.reveal_text, "reveal_text", "include_text"),
            reveal_metadata=_pick(self.reveal_metadata, "reveal_metadata", "include_metadata"),
            reveal_comments=_pick(self.reveal_comments, "reveal_comments", "include_annotations"),
            reveal_images=_pick(self.reveal_images, "reveal_images", "include_images"),
        )


def _validate_mode_inputs(body: JobCreateBody, inputs: list[dict[str, Any]]) -> None:
    refs = [i for i in inputs if i["role"] == "reference"]
    targets = [i for i in inputs if i["role"] == "target"]
    mode = body.compare_mode
    if len({i.project_file_id for i in body.inputs}) != len(body.inputs):
        raise _api_error(422, "DUPLICATE_INPUT", "同一文件实例不能重复加入任务", field_path="inputs")
    if mode == "pair_diff":
        valid = len(refs) == len(targets) == 1
    elif mode == "all_to_all":
        valid = len(targets) >= 2 and not refs
    elif mode == "folder_pair_diff":
        valid = (
            bool(body.pairing_version and refs and targets)
            and all(i["folder_group"] == "old" for i in refs)
            and all(i["folder_group"] == "new" for i in targets)
        )
    elif mode == "corpus_search":
        valid = bool(targets and refs) and all(i["source_kind"] == "corpus_entry" for i in refs)
    else:
        valid = bool(refs and targets)
    if not valid:
        raise _api_error(422, "INVALID_INPUT_ROLES", f"文件角色或数量不符合 {mode} 要求", field_path="inputs")


def _resolve_profile(db: DatabaseManager, pid: str, body: JobCreateBody) -> dict[str, Any]:
    with db.read_connection() as conn:
        row = conn.execute(
            "SELECT canonical_json FROM project_profiles WHERE project_id = ? AND profile_id = ? AND profile_version = ?",
            (pid, body.profile_id, body.profile_version),
        ).fetchone()
    if row:
        config = json.loads(row["canonical_json"])
    else:
        spec = load_builtin_profiles().get(body.profile_id)
        if spec is None or body.profile_version != 1:
            raise _api_error(422, "UNKNOWN_PROFILE", "未找到指定的预设或版本", field_path="profile_id")
        config = spec.model_dump()
    config.update(compare_mode=body.compare_mode, required_channels=body.required_channels)
    if body.quality_tier is not None:
        config["quality_tier"] = body.quality_tier
    for key, value in body.overrides.items():
        if key in {"profile_id", "schema_version", "compare_mode", "required_channels", "quality_tier"}:
            raise _api_error(422, "INVALID_PROFILE", f"禁止覆盖任务字段 {key}", field_path="overrides")
        if isinstance(value, dict) and isinstance(config.get(key), dict):
            config[key].update(value)
        else:
            config[key] = value
    try:
        return ProfileSpec.model_validate(config).model_dump()
    except ValueError as exc:
        raise _api_error(422, "INVALID_PROFILE", str(exc), field_path="overrides") from exc


def _detect_format_from_filename(filename: str) -> str:
    ext = Path(filename).suffix.lower().lstrip(".")
    if ext in (
        "pdf",
        "docx",
        "xlsx",
        "pptx",
        "ofd",
        "txt",
        "md",
        "markdown",
        "csv",
        "jpg",
        "jpeg",
        "png",
        "webp",
        "tif",
        "tiff",
    ):
        return "md" if ext == "markdown" else ext
    return ext or "unknown"


def create_v1_router(
    db: DatabaseManager,
    store: ArtifactStore,
    writer: SingleWriter,
    runner: JobRunner,
    *,
    insecure_lan_http: bool = False,
    network_mode: str = "local",
) -> APIRouter:
    router = APIRouter(prefix="/api/v1")
    sqlite_ver = assert_safe_sqlite_version()
    active_settings = runner.settings_store
    default_models_root = Path(__file__).resolve().parents[2] / "models"

    # 同一键覆盖校验、创建、响应持久化全过程，互不相关的请求可并行。
    # 清理与原件、报告的发布互斥，避免完成清理后又写入工件。
    publish_lock = Lock()
    locks = [Lock() for _ in range(128)]

    def _operation_lock(scope: str, key: str | None):
        return locks[hash((scope, key)) % len(locks)] if key else nullcontext()

    def _current_user(x_veridiff_user: str | None) -> str:
        return (x_veridiff_user or "local_owner").strip() or "local_owner"

    def _require_project_cap(project_id: str, user_id: str, required_cap: str) -> dict[str, Any]:
        """Enforce live project authorization & revocation check on every request (§7.1)."""
        with db.read_connection() as conn:
            proj = conn.execute(
                "SELECT * FROM projects WHERE project_id = ? AND status = 'ACTIVE';",
                (project_id,),
            ).fetchone()
            if proj is None:
                raise _api_error(404, "PROJECT_NOT_FOUND", f"Project {project_id} not found")
            mem = conn.execute(
                "SELECT * FROM members WHERE project_id = ? AND user_id = ?;",
                (project_id, user_id),
            ).fetchone()
            if mem is None or mem["revoked_at"] is not None:
                raise _api_error(403, "FORBIDDEN", f"User {user_id} lacks access to project {project_id}")
            if mem["expires_at"] is not None and str(mem["expires_at"]) < utc_now_iso():
                raise _api_error(403, "MEMBERSHIP_EXPIRED", "Project membership has expired")
            caps = set(json.loads(mem["capabilities_json"] or "[]"))
            if required_cap not in caps and "admin" not in caps:
                raise _api_error(
                    403, "INSUFFICIENT_CAPABILITY", f"Missing required capability: {required_cap}"
                )
            return dict(proj)

    def _verify_result_corpus_auth(result_id: str, user_id: str) -> None:
        """Re-check corpus version authorization live so revoked corpora immediately block old results (§7.1 & A09)."""
        with db.read_connection() as conn:
            row = conn.execute(
                """
                SELECT j.corpus_version_id
                FROM results r
                JOIN jobs j ON r.job_id = j.job_id
                WHERE r.result_id = ?;
                """,
                (result_id,),
            ).fetchone()
        if row is not None and row["corpus_version_id"]:
            try:
                verify_corpus_version_access(db, str(row["corpus_version_id"]), user_id)
            except (CorpusAuthError, KeyError) as exc:
                raise _api_error(403, "CORPUS_ACCESS_REVOKED", str(exc)) from exc

    def _check_idempotency(
        scope_key: str, idem_key: str | None, request_payload: dict[str, Any]
    ) -> tuple[str | None, dict[str, Any] | None]:
        if not idem_key:
            return None, None
        req_digest = sha256_canonical(request_payload)
        with db.read_connection() as conn:
            row = conn.execute(
                "SELECT request_digest, response_status, resource_id, response_json FROM idempotency_keys "
                "WHERE scope_key = ? AND idempotency_key = ?;",
                (scope_key, idem_key),
            ).fetchone()
            if row is not None:
                if row["request_digest"] != req_digest:
                    raise _api_error(
                        409,
                        "IDEMPOTENCY_CONFLICT",
                        "Idempotency-Key already used with a different request payload",
                    )
                cached = json.loads(row["response_json"])
                if not cached and scope_key.endswith(":create_job"):
                    cached = _job_response(str(row["resource_id"]))
                return req_digest, cached
        return req_digest, None

    def _save_idempotency(
        scope_key: str,
        idem_key: str | None,
        req_digest: str | None,
        status_code: int,
        resource_id: str,
        response_obj: dict[str, Any],
    ) -> None:
        if not idem_key or not req_digest:
            return
        with writer._lock, db.writer_transaction(critical=False) as conn:
            conn.execute(
                """
                INSERT INTO idempotency_keys (
                    scope_key, idempotency_key, request_digest, response_status,
                    resource_id, response_json, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(scope_key, idempotency_key) DO UPDATE SET response_json = excluded.response_json
                WHERE idempotency_keys.resource_id = excluded.resource_id
                  AND idempotency_keys.request_digest = excluded.request_digest;
                """,
                (
                    scope_key,
                    idem_key,
                    req_digest,
                    status_code,
                    resource_id,
                    canonical_json(response_obj),
                    utc_now_iso(),
                ),
            )

    def _can_edit_runtime_settings(user_id: str) -> bool:
        if network_mode == "local":
            return True
        if user_id == "local_owner":
            return True
        with db.read_connection() as conn:
            rows = conn.execute(
                """
                SELECT m.capabilities_json, m.expires_at
                FROM members m
                JOIN projects p ON p.project_id = m.project_id
                WHERE m.user_id = ? AND m.revoked_at IS NULL AND p.status = 'ACTIVE';
                """,
                (user_id,),
            ).fetchall()
        now = utc_now_iso()
        for row in rows:
            if row["expires_at"] is not None and str(row["expires_at"]) < now:
                continue
            caps = set(json.loads(row["capabilities_json"] or "[]"))
            if "admin" in caps:
                return True
        return False

    def _require_runtime_settings_write(user_id: str, *, reject_if_running: bool = True) -> None:
        if not _can_edit_runtime_settings(user_id):
            raise _api_error(
                403,
                "FORBIDDEN",
                "仅本机模式或具备管理员权限的用户可修改模型路径与硬件设置",
            )
        if reject_if_running:
            with db.read_connection() as conn:
                busy = conn.execute(
                    "SELECT 1 FROM jobs WHERE status = 'RUNNING' LIMIT 1;"
                ).fetchone()
            if busy is not None:
                raise _api_error(
                    409,
                    "JOB_RUNNING",
                    "当前有正在执行的核查任务，请等待任务完成后再修改模型与硬件设置",
                    retryable=True,
                )

    def _runtime_settings_payload(
        user_id: str,
        *,
        settings_override=None,
        include_hardware: bool = True,
    ) -> dict[str, Any]:
        snap = active_settings.snapshot()
        cfg = settings_override if settings_override is not None else active_settings.current()
        models_root = (
            Path(cfg.models_root).expanduser().resolve()
            if cfg.models_root
            else default_models_root
        )
        ext_statuses = probe_optional_extensions(models_root=models_root)
        intra, inter = cfg.resolved_threads()
        return {
            **snap,
            "settings": cfg.to_dict(),
            "effective_threads": {"intra_op_threads": intra, "inter_op_threads": inter},
            "paths": {
                **mineru.resolved_paths(cfg),
                "models_root": str(models_root),
            },
            "mineru": mineru.capability(cfg, include_hardware=include_hardware),
            "extensions": {k: v.to_dict() for k, v in ext_statuses.items()},
            "network_mode": network_mode,
            "writable": _can_edit_runtime_settings(user_id),
        }

    @router.get("/capabilities")
    def get_capabilities(include_hardware: bool = Query(default=False)) -> dict[str, Any]:
        profiles = load_builtin_profiles()
        cfg = active_settings.current()
        models_root = active_settings.resolved_models_root(default_models_root)
        ext_statuses = probe_optional_extensions(models_root=models_root)
        mineru_cap = mineru.capability(cfg, include_hardware=include_hardware)
        intra, inter = cfg.resolved_threads()
        return {
            "api_version": "v1",
            "app_version": __version__,
            "sqlite_version": sqlite_ver,
            "insecure_lan_http": insecure_lan_http,
            "network_mode": network_mode,
            "mineru": {
                **mineru_cap,
                "device_mode": cfg.device_mode,
                "small_backend": cfg.small_backend,
                "custom_model_dir": bool(cfg.mineru_model_dir),
                "available_tiers": (mineru_cap.get("runtime") or {}).get("available_tiers", []),
                "vlm_available": bool((mineru_cap.get("runtime") or {}).get("vlm_available", False)),
                "effective_threads": {"intra_op_threads": intra, "inter_op_threads": inter},
            },
            "formats": {
                "pdf": {"available": True, "reason": None},
                "docx": {"available": True, "reason": None},
                "xlsx": {"available": True, "reason": None},
                "pptx": {"available": True, "reason": None},
                "ofd": {"available": True, "reason": None},
                "image": {"available": True, "reason": None},
                "tiff": {"available": True, "reason": None},
                "txt": {"available": True, "reason": None},
                "md": {"available": True, "reason": None},
                "csv": {"available": True, "reason": None},
            },
            "channels": {
                "text": {"available": True, "reason": None},
                "header_footer": {"available": True, "reason": None},
                "critical_fields": {"available": True, "reason": None},
                "visual": {"available": True, "reason": None},
                "semantic": {
                    "available": ext_statuses["semantic"].available,
                    "reason": ext_statuses["semantic"].reason,
                },
                "table": {
                    "available": ext_statuses["table"].available,
                    "reason": ext_statuses["table"].reason,
                },
                "metadata": {"available": True, "reason": None},
            },
            "profiles": sorted(profiles.keys()),
            "profile_channels": {pid: spec.required_channels for pid, spec in profiles.items()},
            "limits": {
                "max_single_file_bytes": 2147483648,
                "max_batch_bytes": 10737418240,
                "max_batch_physical_pages": 12000,
            },
        }

    @router.get("/settings/runtime")
    def get_runtime_settings(
        include_hardware: bool = Query(default=True),
        x_veridiff_user: str | None = Header(default=None),
    ) -> dict[str, Any]:
        user_id = _current_user(x_veridiff_user)
        return _runtime_settings_payload(user_id, include_hardware=include_hardware)

    @router.put("/settings/runtime")
    def update_runtime_settings(
        body: RuntimeSettingsPatchBody,
        x_veridiff_user: str | None = Header(default=None),
    ) -> dict[str, Any]:
        user_id = _current_user(x_veridiff_user)
        _require_runtime_settings_write(user_id, reject_if_running=True)
        patch = body.model_dump(exclude_unset=True)
        try:
            active_settings.update(patch)
        except (ValueError, TypeError) as exc:
            raise _api_error(422, "INVALID_RUNTIME_SETTINGS", str(exc)) from exc
        mineru.close_worker()
        mineru.clear_hardware_probe_cache()
        return _runtime_settings_payload(user_id, include_hardware=True)

    @router.post("/settings/runtime/probe")
    def probe_runtime_settings(
        body: RuntimeSettingsPatchBody,
        x_veridiff_user: str | None = Header(default=None),
    ) -> dict[str, Any]:
        user_id = _current_user(x_veridiff_user)
        _require_runtime_settings_write(user_id, reject_if_running=False)
        patch = body.model_dump(exclude_unset=True)
        try:
            candidate = active_settings.preview(patch)
        except (ValueError, TypeError) as exc:
            raise _api_error(422, "INVALID_RUNTIME_SETTINGS", str(exc)) from exc
        return _runtime_settings_payload(
            user_id, settings_override=candidate, include_hardware=True
        )

    @router.get("/profiles")
    def list_profiles() -> dict[str, Any]:
        profiles = load_builtin_profiles()
        return {
            "profiles": [
                {
                    "profile_id": pid,
                    "schema_version": spec.schema_version,
                    "compare_mode": spec.compare_mode,
                    "quality_tier": spec.quality_tier,
                    "required_channels": spec.required_channels,
                }
                for pid, spec in sorted(profiles.items())
            ]
        }

    @router.get("/projects/{pid}/files")
    def list_project_files(
        pid: str,
        x_veridiff_user: str | None = Header(default=None),
    ) -> dict[str, Any]:
        _require_project_cap(pid, _current_user(x_veridiff_user), "read")
        with db.read_connection() as conn:
            rows = conn.execute(
                """
                SELECT pf.*, b.detected_format, b.byte_length, b.sha256
                FROM project_files pf
                JOIN blobs b ON pf.blob_id = b.blob_id
                WHERE pf.project_id = ? AND pf.status = 'ACTIVE'
                ORDER BY pf.created_at DESC;
                """,
                (pid,),
            ).fetchall()
        return {"project_id": pid, "files": [dict(r) for r in rows]}

    @router.get("/projects")
    def list_projects(
        x_veridiff_user: str | None = Header(default=None),
    ) -> dict[str, Any]:
        user_id = _current_user(x_veridiff_user)
        with db.read_connection() as conn:
            rows = conn.execute(
                """
                SELECT p.*
                FROM projects p
                JOIN members m ON p.project_id = m.project_id
                WHERE m.user_id = ? AND m.revoked_at IS NULL AND p.status != 'DELETED'
                ORDER BY p.created_at DESC;
                """,
                (user_id,),
            ).fetchall()
        return {"projects": [dict(r) for r in rows]}

    @router.get("/corpora")
    def api_list_corpora(
        x_veridiff_user: str | None = Header(default=None),
    ) -> dict[str, Any]:
        user_id = _current_user(x_veridiff_user)
        with db.read_connection() as conn:
            rows = conn.execute(
                """
                SELECT c.*
                FROM corpora c
                JOIN corpus_members cm ON c.corpus_id = cm.corpus_id
                WHERE cm.user_id = ? AND cm.revoked_at IS NULL AND c.status = 'ACTIVE'
                ORDER BY c.created_at DESC;
                """,
                (user_id,),
            ).fetchall()
        return {"corpora": [dict(r) for r in rows]}

    @router.post("/projects", status_code=201)
    def create_project(
        body: ProjectCreateBody,
        x_veridiff_user: str | None = Header(default=None),
    ) -> dict[str, Any]:
        user_id = _current_user(x_veridiff_user)
        dom_id = writer.create_domain(f"dom_{body.name}", retention_days=body.retention_days)
        pid = writer.create_project(
            domain_id=dom_id,
            name=body.name,
            description=body.description,
            retention_days=body.retention_days,
        )
        writer.grant_member(project_id=pid, user_id=user_id, capabilities=ALL_CAPABILITIES)
        with db.read_connection() as conn:
            row = conn.execute("SELECT * FROM projects WHERE project_id = ?;", (pid,)).fetchone()
            return dict(row)

    @router.post("/projects/{pid}/profiles", status_code=201)
    def save_project_profile(
        pid: str,
        body: ProfileSubmitBody,
        x_veridiff_user: str | None = Header(default=None),
    ) -> dict[str, Any]:
        user_id = _current_user(x_veridiff_user)
        _require_project_cap(pid, user_id, "edit")
        try:
            spec = parse_profile_yaml(body.yaml_text)
        except ProfileValidationError as exc:
            raise _api_error(422, "INVALID_PROFILE", str(exc), field_path="yaml_text") from exc
        cjson = canonical_json(spec.model_dump())
        digest = hashlib.sha256(cjson.encode("utf-8")).hexdigest()
        now = utc_now_iso()
        with writer._lock, db.writer_transaction(critical=False) as conn:
            ver_row = conn.execute(
                "SELECT COALESCE(MAX(profile_version), 0) AS mv FROM project_profiles "
                "WHERE project_id = ? AND profile_id = ?;",
                (pid, spec.profile_id),
            ).fetchone()
            next_ver = int(ver_row["mv"]) + 1
            conn.execute(
                """
                INSERT INTO project_profiles (
                    project_id, profile_id, profile_version, yaml_text, canonical_json,
                    config_digest, created_by, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?);
                """,
                (pid, spec.profile_id, next_ver, body.yaml_text, cjson, digest, user_id, now),
            )
        return {
            "project_id": pid,
            "profile_id": spec.profile_id,
            "profile_version": next_ver,
            "config_digest": digest,
        }

    @router.put("/projects/{pid}/members/{uid}")
    def grant_member(
        pid: str,
        uid: str,
        body: MemberGrantBody,
        x_veridiff_user: str | None = Header(default=None),
    ) -> dict[str, Any]:
        _require_project_cap(pid, _current_user(x_veridiff_user), "admin")
        mid = writer.grant_member(
            project_id=pid, user_id=uid, capabilities=body.capabilities, expires_at=body.expires_at
        )
        return {"member_id": mid, "project_id": pid, "user_id": uid, "capabilities": body.capabilities}

    @router.delete("/projects/{pid}/members/{uid}", status_code=204)
    def revoke_member(
        pid: str,
        uid: str,
        x_veridiff_user: str | None = Header(default=None),
    ) -> Response:
        _require_project_cap(pid, _current_user(x_veridiff_user), "admin")
        now = utc_now_iso()
        with writer._lock, db.writer_transaction(critical=True) as conn:
            conn.execute(
                "UPDATE members SET revoked_at = ?, updated_at = ? WHERE project_id = ? AND user_id = ?;",
                (now, now, pid, uid),
            )
        return Response(status_code=204)

    @router.post("/projects/{pid}/uploads", status_code=201)
    def create_upload_session(
        pid: str,
        body: UploadCreateBody,
        x_veridiff_user: str | None = Header(default=None),
    ) -> dict[str, Any]:
        user_id = _current_user(x_veridiff_user)
        _require_project_cap(pid, user_id, "edit")
        if body.total_bytes > 2 * 1024**3:
            raise _api_error(413, "FILE_TOO_LARGE", "Single file exceeds 2 GiB quota")
        uid = new_id("upl")
        now = utc_now_iso()
        expires = (datetime.now(UTC) + timedelta(hours=24)).strftime("%Y-%m-%dT%H:%M:%S.%fZ")
        relpath = body.original_relpath or body.filename
        with writer._lock, db.writer_transaction(critical=False) as conn:
            if not conn.execute(
                "SELECT 1 FROM projects WHERE project_id = ? AND status = 'ACTIVE'", (pid,)
            ).fetchone():
                raise _api_error(409, "PROJECT_INACTIVE", "项目已进入清理流程")
            conn.execute(
                """
                INSERT INTO upload_sessions (
                    upload_id, project_id, operator_id, filename, original_relpath, role, folder_group,
                    total_bytes, chunk_size, expected_sha256, status, expires_at, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'OPEN', ?, ?, ?);
                """,
                (
                    uid,
                    pid,
                    user_id,
                    body.filename,
                    relpath,
                    body.role,
                    body.folder_group,
                    body.total_bytes,
                    body.chunk_size,
                    body.expected_sha256,
                    expires,
                    now,
                    now,
                ),
            )
        return {"upload_id": uid, "project_id": pid, "chunk_size": body.chunk_size, "expires_at": expires}

    @router.get("/projects/{pid}/uploads/{upload_id}")
    def get_upload_session(
        pid: str,
        upload_id: str,
        x_veridiff_user: str | None = Header(default=None),
    ) -> dict[str, Any]:
        _require_project_cap(pid, _current_user(x_veridiff_user), "edit")
        with db.read_connection() as conn:
            sess = conn.execute(
                "SELECT * FROM upload_sessions WHERE upload_id = ? AND project_id = ?;",
                (upload_id, pid),
            ).fetchone()
            if sess is None:
                raise _api_error(404, "UPLOAD_NOT_FOUND", "Upload session not found")
            chunks = conn.execute(
                "SELECT chunk_no, byte_length, sha256 FROM upload_chunks WHERE upload_id = ? ORDER BY chunk_no;",
                (upload_id,),
            ).fetchall()
            return {
                "upload_id": upload_id,
                "status": sess["status"],
                "total_bytes": int(sess["total_bytes"]),
                "received_chunks": [int(c["chunk_no"]) for c in chunks],
            }

    @router.put("/projects/{pid}/uploads/{upload_id}/chunks/{n}")
    async def upload_chunk(
        pid: str,
        upload_id: str,
        n: int,
        request: Request,
        x_veridiff_user: str | None = Header(default=None),
        x_chunk_sha256: str | None = Header(default=None),
    ) -> dict[str, Any]:
        _require_project_cap(pid, _current_user(x_veridiff_user), "edit")
        with db.read_connection() as conn:
            sess = conn.execute(
                "SELECT * FROM upload_sessions WHERE upload_id = ? AND project_id = ?;",
                (upload_id, pid),
            ).fetchone()
            if sess is None:
                raise _api_error(404, "UPLOAD_NOT_FOUND", "Upload session not found")
            if sess["status"] != "OPEN":
                raise _api_error(409, "UPLOAD_NOT_OPEN", f"Upload is in status {sess['status']}")

        data = await request.body()
        digest = hashlib.sha256(data).hexdigest()
        if x_chunk_sha256 and x_chunk_sha256.lower() != digest:
            raise _api_error(422, "CHUNK_CHECKSUM_MISMATCH", "Uploaded chunk SHA-256 mismatch")

        rel = Path("staging") / upload_id / f"chunk_{n:06d}.bin"
        offset = n * int(sess["chunk_size"])
        with _operation_lock("upload", upload_id), writer._lock, db.writer_transaction() as conn:
            if not conn.execute(
                "SELECT 1 FROM upload_sessions WHERE upload_id = ? AND status = 'OPEN'", (upload_id,)
            ).fetchone():
                raise _api_error(409, "UPLOAD_NOT_OPEN", "上传已结束")
            store.write_atomic(store.data_root / rel, data)
            conn.execute(
                """
                INSERT INTO upload_chunks (upload_id, chunk_no, byte_offset, byte_length, sha256, staging_relpath, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(upload_id, chunk_no) DO UPDATE SET
                    byte_length = excluded.byte_length,
                    sha256 = excluded.sha256,
                    staging_relpath = excluded.staging_relpath;
                """,
                (upload_id, n, offset, len(data), digest, rel.as_posix(), utc_now_iso()),
            )
        return {"upload_id": upload_id, "chunk_no": n, "byte_length": len(data), "sha256": digest}

    @router.post("/projects/{pid}/uploads/{upload_id}/complete", status_code=201)
    def complete_upload(
        pid: str,
        upload_id: str,
        x_veridiff_user: str | None = Header(default=None),
    ) -> dict[str, Any]:
        with _operation_lock("upload", upload_id), publish_lock:
            proj = _require_project_cap(pid, _current_user(x_veridiff_user), "edit")
            return _complete_upload(pid, upload_id, proj)

    def _complete_upload(pid: str, upload_id: str, proj: dict[str, Any]) -> dict[str, Any]:
        with db.read_connection() as conn:
            sess = conn.execute(
                "SELECT * FROM upload_sessions WHERE upload_id = ? AND project_id = ?;",
                (upload_id, pid),
            ).fetchone()
            if sess is None:
                raise _api_error(404, "UPLOAD_NOT_FOUND", "Upload session not found")
            if sess["status"] == "COMPLETED":
                saved = conn.execute(
                    "SELECT pf.project_file_id, b.blob_id, b.sha256, b.byte_length, b.detected_format "
                    "FROM project_files pf JOIN blobs b ON pf.blob_id = b.blob_id WHERE pf.project_file_id = ?",
                    (sess["project_file_id"],),
                ).fetchone()
                return {**dict(saved), "role": sess["role"]}
            if sess["status"] != "OPEN":
                raise _api_error(409, "UPLOAD_NOT_OPEN", "上传已结束")
            chunks = conn.execute(
                "SELECT * FROM upload_chunks WHERE upload_id = ? ORDER BY chunk_no;",
                (upload_id,),
            ).fetchall()

        assembled = b"".join(store.read_relpath(str(c["staging_relpath"])) for c in chunks)
        if len(assembled) != int(sess["total_bytes"]):
            raise _api_error(
                422,
                "SIZE_MISMATCH",
                f"Assembled bytes {len(assembled)} != declared total_bytes {sess['total_bytes']}",
            )
        actual_sha = hashlib.sha256(assembled).hexdigest()
        if sess["expected_sha256"] and str(sess["expected_sha256"]).lower() != actual_sha:
            raise _api_error(422, "SHA256_MISMATCH", "Assembled file SHA-256 mismatch")

        domain_id = str(proj["domain_id"])
        blob_rel, blob_sha, blob_len = store.store_blob(domain_id, assembled)
        detected_fmt = _detect_format_from_filename(str(sess["filename"]))
        blob_id = writer.upsert_blob(
            domain_id=domain_id,
            sha256=blob_sha,
            byte_length=blob_len,
            detected_format=detected_fmt,
            storage_relpath=blob_rel,
        )
        pf_id = writer.add_project_file(
            project_id=pid,
            blob_id=blob_id,
            original_relpath=str(sess["original_relpath"]),
            display_name=str(sess["filename"]),
            role=str(sess["role"]),
            folder_group=sess["folder_group"],
            upload_id=upload_id,
        )
        # 事务已提交，失败的分片删除由项目清理重试。
        for chunk in chunks:
            try:
                store.remove_file(chunk["staging_relpath"])
            except OSError:
                continue
        return {
            "project_file_id": pf_id,
            "blob_id": blob_id,
            "sha256": blob_sha,
            "byte_length": blob_len,
            "detected_format": detected_fmt,
            "role": sess["role"],
        }

    @router.patch("/projects/{pid}/files/{fid}")
    def patch_project_file(
        pid: str,
        fid: str,
        body: FilePatchBody,
        x_veridiff_user: str | None = Header(default=None),
    ) -> dict[str, Any]:
        _require_project_cap(pid, _current_user(x_veridiff_user), "edit")
        with writer._lock, db.writer_transaction(critical=False) as conn:
            row = conn.execute(
                "SELECT * FROM project_files WHERE project_file_id = ? AND project_id = ?;",
                (fid, pid),
            ).fetchone()
            if row is None:
                raise _api_error(404, "FILE_NOT_FOUND", "Project file not found")
            new_role = body.role if body.role is not None else row["role"]
            new_grp = body.folder_group if body.folder_group is not None else row["folder_group"]
            new_scope = (
                canonical_json(body.default_scope)
                if body.default_scope is not None
                else row["default_scope_json"]
            )
            conn.execute(
                "UPDATE project_files SET role = ?, folder_group = ?, default_scope_json = ?, updated_at = ? "
                "WHERE project_file_id = ?;",
                (new_role, new_grp, new_scope, utc_now_iso(), fid),
            )
        return {"project_file_id": fid, "role": new_role, "folder_group": new_grp}

    @router.delete("/projects/{pid}/files/{fid}", status_code=204)
    def delete_project_file(
        pid: str,
        fid: str,
        x_veridiff_user: str | None = Header(default=None),
    ) -> Response:
        _require_project_cap(pid, _current_user(x_veridiff_user), "edit")
        with writer._lock, db.writer_transaction(critical=False) as conn:
            row = conn.execute(
                "SELECT project_file_id FROM project_files WHERE project_file_id = ? AND project_id = ? AND status = 'ACTIVE';",
                (fid, pid),
            ).fetchone()
            if row is None:
                raise _api_error(404, "FILE_NOT_FOUND", "Project file not found")
            conn.execute(
                "UPDATE project_files SET status = 'DELETED', updated_at = ? WHERE project_file_id = ?;",
                (utc_now_iso(), fid),
            )
        return Response(status_code=204)

    def _apply_manual_pairings(
        proposal: dict[str, Any],
        old_files: list[dict[str, Any]],
        new_files: list[dict[str, Any]],
        manual_pairs: list[PairingConfirmItem],
    ) -> dict[str, Any]:
        old_by_id = {f["project_file_id"]: f for f in old_files}
        new_by_id = {f["project_file_id"]: f for f in new_files}
        excluded_old_ids = {f["project_file_id"] for f in proposal.get("excluded_old") or []}
        excluded_new_ids = {f["project_file_id"] for f in proposal.get("excluded_new") or []}

        confirmed: list[dict[str, Any]] = []
        used_old: set[str] = set()
        used_new: set[str] = set()
        pending_lookup = {
            (p["old_file_id"], p["new_file_id"]): p for p in proposal.get("pending_pairings") or []
        }

        for c in proposal["confirmed"]:
            confirmed.append(c)
            used_old.add(c["old_file_id"])
            used_new.add(c["new_file_id"])

        for manual in manual_pairs:
            if manual.old_file_id not in old_by_id or manual.new_file_id not in new_by_id:
                raise _api_error(
                    422,
                    "INVALID_PAIRING_FILE",
                    f"Pair ({manual.old_file_id}, {manual.new_file_id}) must reference active old/new files",
                )
            if manual.old_file_id in excluded_old_ids or manual.new_file_id in excluded_new_ids:
                raise _api_error(
                    422,
                    "INVALID_PAIRING_FILE",
                    "Excluded files cannot be confirmed as active pairs",
                )
            if manual.old_file_id in used_old or manual.new_file_id in used_new:
                raise _api_error(
                    422,
                    "DUPLICATE_PAIRING_ASSIGNMENT",
                    "A file cannot be assigned to multiple confirmed pairs",
                )
            used_old.add(manual.old_file_id)
            used_new.add(manual.new_file_id)
            base_cand = pending_lookup.get((manual.old_file_id, manual.new_file_id)) or {}
            of = old_by_id[manual.old_file_id]
            nf = new_by_id[manual.new_file_id]
            same_content = bool(of.get("sha256") and of.get("sha256") == nf.get("sha256"))
            confirmed.append(
                {
                    **base_cand,
                    "old_file_id": manual.old_file_id,
                    "new_file_id": manual.new_file_id,
                    "old_relpath": of["original_relpath"],
                    "new_relpath": nf["original_relpath"],
                    "old_bytes": of.get("byte_length"),
                    "new_bytes": nf.get("byte_length"),
                    "same_content": same_content,
                    "match_kind": "MANUAL",
                    "status": "CONFIRMED",
                    "reason": base_cand.get("reason") or "MANUAL_CONFIRMED",
                    "reason_label": base_cand.get("reason_label") or "人工确认配对",
                }
            )

        remaining_pending = [
            p
            for p in proposal["pending_pairings"]
            if p["old_file_id"] not in used_old and p["new_file_id"] not in used_new
        ]
        involved_old = used_old | excluded_old_ids | {p["old_file_id"] for p in remaining_pending}
        involved_new = used_new | excluded_new_ids | {p["new_file_id"] for p in remaining_pending}
        rem_unpaired_old = [
            {
                "project_file_id": f["project_file_id"],
                "original_relpath": f["original_relpath"],
                "display_name": f["display_name"],
                "byte_length": f.get("byte_length"),
                "sha256": f.get("sha256"),
            }
            for f in old_files
            if f["project_file_id"] not in involved_old
        ]
        rem_unpaired_new = [
            {
                "project_file_id": f["project_file_id"],
                "original_relpath": f["original_relpath"],
                "display_name": f["display_name"],
                "byte_length": f.get("byte_length"),
                "sha256": f.get("sha256"),
            }
            for f in new_files
            if f["project_file_id"] not in involved_new
        ]

        identical_pairs = sum(1 for c in confirmed if c.get("same_content"))
        stats = dict(proposal.get("rule_stats") or {})
        stats.update(
            {
                "confirmed_count": len(confirmed),
                "identical_pairs": identical_pairs,
                "modified_pairs": len(confirmed) - identical_pairs,
                "pending_count": len(remaining_pending),
                "unpaired_old_count": len(rem_unpaired_old),
                "unpaired_new_count": len(rem_unpaired_new),
            }
        )
        return {
            "confirmed": confirmed,
            "pending_pairings": remaining_pending,
            "unpaired_old": rem_unpaired_old,
            "unpaired_new": rem_unpaired_new,
            "excluded_old": proposal.get("excluded_old") or [],
            "excluded_new": proposal.get("excluded_new") or [],
            "rule_stats": stats,
            "applied_rules": proposal.get("applied_rules") or {},
        }

    @router.post("/projects/{pid}/pairings")
    def manage_folder_pairings(
        pid: str,
        body: PairingRequestBody,
        x_veridiff_user: str | None = Header(default=None),
    ) -> dict[str, Any]:
        """Preview or confirm folder_pair_diff pairings with optional filter/move rules (§1.3 & §6.1)."""
        user_id = _current_user(x_veridiff_user)
        _require_project_cap(pid, user_id, "edit")
        old_files, new_files = load_folder_files(db, pid)
        rules_obj = body.rules.to_rules() if body.rules else None
        proposal = compute_pairing_proposal(old_files, new_files, rules=rules_obj)

        if body.action == "preview":
            return {"action": "preview", **proposal}
        if body.action != "confirm":
            raise _api_error(422, "INVALID_PAIRING_ACTION", f"Unsupported action: {body.action!r}")

        merged = _apply_manual_pairings(proposal, old_files, new_files, body.confirmed_pairs)
        ver = persist_pairings(
            db,
            writer,
            project_id=pid,
            confirmed_pairs=merged["confirmed"],
            pending_pairings=merged["pending_pairings"],
            unpaired_old=merged["unpaired_old"],
            unpaired_new=merged["unpaired_new"],
            operator_id=user_id,
        )
        return {
            "action": "confirm",
            "pairing_version": ver,
            **merged,
        }

    @router.post("/projects/{pid}/pairings/sync-manifest")
    def export_folder_sync_manifest(
        pid: str,
        body: SyncManifestRequestBody,
        x_veridiff_user: str | None = Header(default=None),
    ) -> Response:
        """Generate an audit-ready folder synchronization action manifest (JSON, CSV, or Markdown)."""
        user_id = _current_user(x_veridiff_user)
        _require_project_cap(pid, user_id, "read")
        old_files, new_files = load_folder_files(db, pid)
        rules_obj = body.rules.to_rules() if body.rules else None
        proposal = compute_pairing_proposal(old_files, new_files, rules=rules_obj)
        merged = (
            _apply_manual_pairings(proposal, old_files, new_files, body.confirmed_pairs)
            if body.confirmed_pairs
            else proposal
        )
        manifest = build_folder_sync_manifest(merged, direction=body.direction, project_id=pid)

        if body.format == "csv":
            data = render_sync_manifest_csv(manifest)
            return Response(
                content=data,
                media_type="text/csv; charset=utf-8",
                headers={
                    "Content-Disposition": f'attachment; filename="VeriDiff_sync_{pid}_{body.direction}.csv"'
                },
            )
        if body.format == "markdown":
            data = render_sync_manifest_markdown(manifest)
            return Response(
                content=data,
                media_type="text/markdown; charset=utf-8",
                headers={
                    "Content-Disposition": f'attachment; filename="VeriDiff_sync_{pid}_{body.direction}.md"'
                },
            )
        return Response(
            content=json.dumps(manifest, ensure_ascii=False, indent=2).encode("utf-8"),
            media_type="application/json; charset=utf-8",
            headers={
                "Content-Disposition": f'attachment; filename="VeriDiff_sync_{pid}_{body.direction}.json"'
            },
        )

    def _job_response(job_id: str) -> dict[str, Any]:
        with db.read_connection() as conn:
            row = conn.execute(
                "SELECT j.project_id, j.status, j.run_epoch, r.result_id FROM jobs j "
                "LEFT JOIN results r ON j.job_id = r.job_id WHERE j.job_id = ?",
                (job_id,),
            ).fetchone()
        return {
            "job_id": job_id, "status": row["status"], "run_epoch": int(row["run_epoch"]),
            "queue_position": 0, "status_url": f"/api/v1/projects/{row['project_id']}/jobs/{job_id}",
            "result_id": row["result_id"],
        }

    @router.post("/projects/{pid}/jobs", status_code=202)
    def create_job(
        pid: str,
        body: JobCreateBody,
        x_veridiff_user: str | None = Header(default=None),
        idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
    ) -> dict[str, Any]:
        user_id = _current_user(x_veridiff_user)
        _require_project_cap(pid, user_id, "execute")

        scope_key = f"{user_id}:{pid}:create_job"
        with _operation_lock(scope_key, idempotency_key):
            return _create_job(pid, body, user_id, scope_key, idempotency_key)

    def _create_job(
        pid: str, body: JobCreateBody, user_id: str, scope_key: str, idempotency_key: str | None,
    ) -> dict[str, Any]:
        req_digest, cached_resp = _check_idempotency(scope_key, idempotency_key, body.model_dump())
        if cached_resp is not None:
            return cached_resp

        frozen_cfg = _resolve_profile(db, pid, body)
        try:
            validate_required_extensions(
                body.required_channels,
                models_root=active_settings.resolved_models_root(default_models_root),
            )
        except MissingRequiredExtensionError as exc:
            raise _api_error(422, "MISSING_REQUIRED_EXTENSION", str(exc), field_path="required_channels") from exc

        # Validate input project_file_ids belong to THIS project and role matches (§6.1)
        resolved_inputs: list[dict[str, Any]] = []
        with db.read_connection() as conn:
            for item in body.inputs:
                pf = conn.execute(
                    "SELECT * FROM project_files WHERE project_file_id = ? AND project_id = ? AND status = 'ACTIVE';",
                    (item.project_file_id, pid),
                ).fetchone()
                if pf is None:
                    raise _api_error(
                        422,
                        "INVALID_INPUT_FILE",
                        f"File {item.project_file_id} not found in project {pid}",
                        field_path="inputs",
                    )
                if pf["role"] != item.role:
                    raise _api_error(
                        422,
                        "ROLE_MISMATCH",
                        f"File {item.project_file_id} role is {pf['role']}, requested {item.role}",
                        field_path="inputs",
                    )
                resolved_inputs.append(
                    {
                        "source_kind": "project_file",
                        "project_file_id": pf["project_file_id"],
                        "blob_id": pf["blob_id"],
                        "role": item.role,
                        "folder_group": pf["folder_group"],
                        "scope": item.scope,
                        "selected_view": (
                            frozen_cfg["docx"]["selected_view"] if item.selected_view == "default" else item.selected_view
                        ),
                        "display_name": pf["display_name"],
                        "original_relpath": pf["original_relpath"],
                    }
                )

        if body.compare_mode == "corpus_search":
            if not body.corpus_version_id:
                raise _api_error(
                    422, "CORPUS_VERSION_REQUIRED", "corpus_search requires corpus_version_id", field_path="corpus_version_id"
                )
            try:
                verify_corpus_version_access(db, body.corpus_version_id, user_id)
            except KeyError as exc:
                raise _api_error(404, "CORPUS_VERSION_NOT_FOUND", str(exc)) from exc
            except CorpusAuthError as exc:
                raise _api_error(403, "CORPUS_FORBIDDEN", str(exc)) from exc
            for cent in load_corpus_version_entries(db, body.corpus_version_id):
                resolved_inputs.append(
                    {
                        "source_kind": "corpus_entry",
                        "corpus_entry_id": cent["corpus_entry_id"],
                        "blob_id": cent["blob_id"],
                        "role": "reference",
                        "scope": {},
                        "selected_view": "accepted",
                        "display_name": cent["display_name"],
                        "original_relpath": cent["original_relpath"],
                    }
                )

        _validate_mode_inputs(body, resolved_inputs)
        if mineru.TEXT_CHANNELS.intersection(body.required_channels):
            with db.read_connection() as conn:
                parser_formats = [
                    fmt
                    for inp in resolved_inputs
                    if (
                        fmt := conn.execute(
                            "SELECT detected_format FROM blobs WHERE blob_id=?", (inp["blob_id"],)
                        )
                        .fetchone()["detected_format"]
                        .lower()
                    )
                    in mineru.SUPPORTED_FORMATS
                ]
            if parser_formats:
                try:
                    runtime = mineru.verify_runtime(active_settings.current())
                except mineru.MineruUnavailableError as exc:
                    raise _api_error(
                        422, "MINERU_UNAVAILABLE", str(exc), field_path="overrides.ocr.engine",
                    ) from exc
                for fmt in set(parser_formats):
                    tier = mineru.mineru_tier(frozen_cfg, fmt)
                    try:
                        mineru.require_tier_available(runtime, tier)
                    except mineru.MineruUnavailableError as exc:
                        raise _api_error(
                            422, "MINERU_TIER_UNAVAILABLE", str(exc), field_path="overrides.ocr.tier",
                        ) from exc
                frozen_cfg["mineru_runtime"] = runtime
        if body.compare_mode == "folder_pair_diff":
            with db.read_connection() as conn:
                if not conn.execute(
                    "SELECT 1 FROM file_pairings WHERE project_id = ? AND pairing_version = ?",
                    (pid, body.pairing_version),
                ).fetchone():
                    raise _api_error(422, "INVALID_PAIRING_VERSION", "目录配对版本不存在")

        with publish_lock:
            _require_project_cap(pid, user_id, "execute")
            job_id, _ = writer.create_job(
                idempotency=(scope_key, idempotency_key, req_digest) if idempotency_key and req_digest else None,
                project_id=pid,
                compare_mode=body.compare_mode,
                profile_id=body.profile_id,
                profile_version=body.profile_version,
                quality_tier=str(frozen_cfg["quality_tier"]),
                frozen_config=frozen_cfg,
                required_channels=body.required_channels,
                inputs=resolved_inputs,
                created_by=user_id,
                pairing_version=body.pairing_version,
                corpus_version_id=body.corpus_version_id,
            )

        if body.execute_sync:
            runner.execute_job(job_id)
        else:
            runner.submit(job_id)
        resp = _job_response(job_id)
        _save_idempotency(scope_key, idempotency_key, req_digest, 202, job_id, resp)
        return resp

    @router.get("/projects/{pid}/jobs")
    def list_jobs(
        pid: str,
        limit: int = Query(default=40, ge=1, le=200),
        x_veridiff_user: str | None = Header(default=None),
    ) -> dict[str, Any]:
        _require_project_cap(pid, _current_user(x_veridiff_user), "read")
        with db.read_connection() as conn:
            rows = conn.execute(
                """
                SELECT j.*, r.result_id, r.coverage, r.outcome,
                       r.selected_units, r.fully_checked_units
                FROM jobs j
                LEFT JOIN results r ON r.job_id = j.job_id AND r.status = 'ACTIVE'
                WHERE j.project_id = ?
                ORDER BY j.created_at DESC
                LIMIT ?;
                """,
                (pid, limit),
            ).fetchall()
            jobs_out: list[dict[str, Any]] = []
            for row in rows:
                jid = str(row["job_id"])
                inp_rows = conn.execute(
                    "SELECT display_name, role FROM job_inputs WHERE job_id = ? "
                    "ORDER BY CASE role WHEN 'reference' THEN 0 WHEN 'target' THEN 1 ELSE 2 END, rowid;",
                    (jid,),
                ).fetchall()
                done_units = int(
                    conn.execute(
                        "SELECT COUNT(*) AS c FROM work_items WHERE job_id = ? AND stage = 'EXTRACT' AND status = 'COMMITTED';",
                        (jid,),
                    ).fetchone()["c"]
                )
                jobs_out.append(
                    {
                        "job_id": jid,
                        "compare_mode": row["compare_mode"],
                        "profile_id": row["profile_id"],
                        "quality_tier": row["quality_tier"],
                        "required_channels": json.loads(row["required_channels_json"] or "[]"),
                        "status": row["status"],
                        "stage": row["stage"],
                        "run_epoch": int(row["run_epoch"]),
                        "result_id": row["result_id"],
                        "coverage": row["coverage"],
                        "outcome": row["outcome"],
                        "selected_units": int(row["selected_units"] or 0),
                        "fully_checked_units": int(row["fully_checked_units"] or 0),
                        "completed_units": done_units,
                        "total_inputs": len(inp_rows),
                        "input_names": [str(r["display_name"]) for r in inp_rows[:6]],
                        "error_code": row["error_code"],
                        "error_message": row["error_message"],
                        "created_at": row["created_at"],
                        "finished_at": row["finished_at"],
                    }
                )
        return {"project_id": pid, "jobs": jobs_out}

    @router.get("/projects/{pid}/jobs/{jid}")
    def get_job(
        pid: str,
        jid: str,
        x_veridiff_user: str | None = Header(default=None),
    ) -> dict[str, Any]:
        _require_project_cap(pid, _current_user(x_veridiff_user), "read")
        with db.read_connection() as conn:
            jrow = conn.execute(
                "SELECT * FROM jobs WHERE job_id = ? AND project_id = ?;", (jid, pid)
            ).fetchone()
            if jrow is None:
                raise _api_error(404, "JOB_NOT_FOUND", "Job not found")
            rrow = conn.execute(
                "SELECT result_id, coverage, outcome, selected_units FROM results WHERE job_id = ?;",
                (jid,),
            ).fetchone()
            done_units = int(
                conn.execute(
                    "SELECT COUNT(*) AS c FROM work_items WHERE job_id = ? AND stage = 'EXTRACT' AND status = 'COMMITTED';",
                    (jid,),
                ).fetchone()["c"]
            )
            total_inputs = int(
                conn.execute("SELECT COUNT(*) AS c FROM job_inputs WHERE job_id = ?;", (jid,)).fetchone()["c"]
            )
            inv_row = conn.execute(
                "SELECT payload_json FROM job_events WHERE job_id = ? AND event_type = 'INVENTORY_READY' "
                "ORDER BY event_seq DESC LIMIT 1;",
                (jid,),
            ).fetchone()
            ev_row = conn.execute(
                "SELECT event_seq, stage, event_type, payload_json, created_at FROM job_events "
                "WHERE job_id = ? ORDER BY event_seq DESC LIMIT 1;",
                (jid,),
            ).fetchone()
            out = dict(jrow)
            out["result_id"] = rrow["result_id"] if rrow else None
            out["coverage"] = rrow["coverage"] if rrow else None
            out["outcome"] = rrow["outcome"] if rrow else None
            out["completed_units"] = done_units
            out["total_inputs"] = total_inputs
            live_prog = runner.get_job_progress(jid)
            if live_prog is not None:
                out.update(live_prog.to_api_dict())
            else:
                inv_payload = json.loads(inv_row["payload_json"] or "{}") if inv_row else {}
                fallback_total = (
                    int(rrow["selected_units"])
                    if (rrow is not None and rrow["selected_units"] is not None)
                    else inv_payload.get("total_units")
                )
                status = str(jrow["status"])
                if status == "SUCCEEDED":
                    fallback_pct: float | None = 100.0
                    fallback_eta: int | None = 0
                elif fallback_total and int(fallback_total) > 0:
                    fallback_pct = round(min(99.0, 2.0 + 86.0 * (done_units / int(fallback_total))), 1)
                    fallback_eta = None
                else:
                    fallback_pct = None
                    fallback_eta = None
                out["total_units"] = int(fallback_total) if fallback_total is not None else None
                out["progress_pct"] = fallback_pct
                out["eta_seconds"] = fallback_eta
                out["current_phase"] = "completed" if status == "SUCCEEDED" else str(jrow["stage"]).lower()
                out["current_input_name"] = None
                out["phase_detail"] = None
            out["latest_event"] = (
                {
                    "event_seq": int(ev_row["event_seq"]),
                    "stage": ev_row["stage"],
                    "event_type": ev_row["event_type"],
                    "data": json.loads(ev_row["payload_json"] or "{}"),
                    "created_at": ev_row["created_at"],
                }
                if ev_row
                else None
            )
            return out

    @router.get("/projects/{pid}/jobs/{jid}/events")
    def stream_job_events(
        pid: str,
        jid: str,
        x_veridiff_user: str | None = Header(default=None),
        last_event_id: str | None = Header(default=None, alias="Last-Event-ID"),
    ) -> StreamingResponse:
        """SSE stream with monotonic event_seq and Last-Event-ID resume (§6.1 & A08)."""
        _require_project_cap(pid, _current_user(x_veridiff_user), "read")
        after_seq = int(last_event_id) if (last_event_id and last_event_id.isdigit()) else 0
        with db.read_connection() as conn:
            rows = conn.execute(
                "SELECT * FROM job_events WHERE job_id = ? AND event_seq > ? ORDER BY event_seq;",
                (jid, after_seq),
            ).fetchall()

        def _gen():
            for row in rows:
                payload = {
                    "job_id": row["job_id"],
                    "run_epoch": int(row["run_epoch"]),
                    "stage": row["stage"],
                    "event_type": row["event_type"],
                    "data": json.loads(row["payload_json"] or "{}"),
                    "created_at": row["created_at"],
                }
                yield f"id: {row['event_seq']}\nevent: {row['event_type']}\ndata: {json.dumps(payload, ensure_ascii=False)}\n\n"

        return StreamingResponse(_gen(), media_type="text/event-stream")

    @router.post("/projects/{pid}/jobs/{jid}/cancel", status_code=202)
    def cancel_job(
        pid: str,
        jid: str,
        x_veridiff_user: str | None = Header(default=None),
    ) -> dict[str, Any]:
        _require_project_cap(pid, _current_user(x_veridiff_user), "execute")
        try:
            new_epoch = writer.cancel_job(jid)
        except KeyError as exc:
            raise _api_error(404, "JOB_NOT_FOUND", str(exc)) from exc
        except RuntimeError as exc:
            raise _api_error(409, "INVALID_JOB_STATE", str(exc)) from exc
        return {"job_id": jid, "status": "CANCELED", "run_epoch": new_epoch}

    @router.post("/projects/{pid}/jobs/{jid}/resume", status_code=202)
    def resume_job(
        pid: str,
        jid: str,
        execute_sync: bool = Query(default=True),
        x_veridiff_user: str | None = Header(default=None),
    ) -> dict[str, Any]:
        _require_project_cap(pid, _current_user(x_veridiff_user), "execute")
        try:
            new_epoch = writer.resume_job(jid)
        except KeyError as exc:
            raise _api_error(404, "JOB_NOT_FOUND", str(exc)) from exc
        except RuntimeError as exc:
            raise _api_error(409, "INVALID_JOB_STATE", str(exc)) from exc
        if execute_sync:
            res_id = runner.execute_job(jid)
        else:
            runner.submit(jid)
            res_id = None
        return {"job_id": jid, "run_epoch": new_epoch, "result_id": res_id}

    @router.get("/projects/{pid}/results/{rid}/summary")
    def get_result_summary(
        pid: str,
        rid: str,
        x_veridiff_user: str | None = Header(default=None),
    ) -> dict[str, Any]:
        user_id = _current_user(x_veridiff_user)
        _require_project_cap(pid, user_id, "read")
        _verify_result_corpus_auth(rid, user_id)
        with db.read_connection() as conn:
            row = conn.execute(
                "SELECT * FROM results WHERE result_id = ? AND project_id = ?;", (rid, pid)
            ).fetchone()
            if row is None:
                raise _api_error(404, "RESULT_NOT_FOUND", "Result not found")
            summary = json.loads(row["summary_json"] or "{}")
            job_row = conn.execute(
                "SELECT compare_mode, required_channels_json, profile_id FROM jobs WHERE job_id = ?;",
                (row["job_id"],),
            ).fetchone()
            inp_rows = conn.execute(
                """
                SELECT ji.input_id, ji.display_name, ji.original_relpath, ji.role, b.detected_format,
                       (SELECT COUNT(*) FROM result_units ru WHERE ru.result_id = ? AND ru.input_id = ji.input_id) AS unit_count,
                       EXISTS(
                           SELECT 1 FROM result_units ru
                           JOIN extractions e ON e.extraction_id = ru.extraction_id
                           WHERE ru.result_id = ? AND ru.input_id = ji.input_id
                             AND (e.geometry_json LIKE '%"preview_relpath"%' OR b.detected_format = 'pdf')
                       ) AS has_visual
                FROM job_inputs ji
                JOIN blobs b ON b.blob_id = ji.blob_id
                WHERE ji.job_id = ?
                ORDER BY ji.created_at, ji.input_id;
                """,
                (rid, rid, row["job_id"]),
            ).fetchall()
            inputs_map = {
                str(ir["input_id"]): {
                    "input_id": str(ir["input_id"]),
                    "display_name": str(ir["display_name"]),
                    "original_relpath": str(ir["original_relpath"]),
                    "detected_format": str(ir["detected_format"]),
                    "role": str(ir["role"]),
                    "unit_count": int(ir["unit_count"] or 0),
                    "has_visual": bool(ir["has_visual"]),
                }
                for ir in inp_rows
            }
            return {
                "actual_backend": json.loads(row["actual_backend_json"] or "{}"),
                "job_id": row["job_id"],
                "result_id": row["result_id"],
                "result_version": int(row["result_version"]),
                "compare_mode": job_row["compare_mode"] if job_row else summary.get("compare_mode"),
                "profile_id": job_row["profile_id"] if job_row else None,
                "required_channels": json.loads(job_row["required_channels_json"] or "[]") if job_row else [],
                "availability": row["availability"],
                "coverage": row["coverage"],
                "outcome": row["outcome"],
                "selected_units": int(row["selected_units"]),
                "fully_checked_units": int(row["fully_checked_units"]),
                "gaps": json.loads(row["gaps_json"] or "[]"),
                "unpaired_old": summary.get("unpaired_old", []),
                "unpaired_new": summary.get("unpaired_new", []),
                "pending_pairings": summary.get("pending_pairings", []),
                "metadata_clues": summary.get("metadata_clues", []),
                "input_metadata": summary.get("input_metadata", {}),
                "shared_groups": summary.get("shared_groups", []),
                "retrieval_strategy": summary.get("retrieval_strategy"),
                "visual_index_stats": summary.get("visual_index_stats"),
                "visual_clusters": summary.get("visual_clusters", []),
                "inputs": inputs_map,
            }

    @router.get("/projects/{pid}/results/{rid}/matrix")
    def get_result_matrix(
        pid: str,
        rid: str,
        x_veridiff_user: str | None = Header(default=None),
    ) -> dict[str, Any]:
        user_id = _current_user(x_veridiff_user)
        _require_project_cap(pid, user_id, "read")
        _verify_result_corpus_auth(rid, user_id)
        with db.read_connection() as conn:
            res = conn.execute(
                "SELECT result_version, job_id FROM results WHERE result_id = ? AND project_id = ?;", (rid, pid)
            ).fetchone()
            if res is None:
                raise _api_error(404, "RESULT_NOT_FOUND", "Result not found")
            inp_rows = conn.execute(
                """
                SELECT ji.input_id, ji.display_name, ji.original_relpath, b.detected_format,
                       (SELECT COUNT(*) FROM result_units ru WHERE ru.result_id = ? AND ru.input_id = ji.input_id) AS unit_count
                FROM job_inputs ji
                JOIN blobs b ON b.blob_id = ji.blob_id
                WHERE ji.job_id = ?;
                """,
                (rid, res["job_id"]),
            ).fetchall()
            inp_meta = {str(r["input_id"]): dict(r) for r in inp_rows}
            ev_counts = {
                str(r["pair_id"]): int(r["c"])
                for r in conn.execute(
                    "SELECT pair_id, COUNT(*) AS c FROM evidence WHERE pair_id IN (SELECT pair_id FROM pairs WHERE result_id = ?) GROUP BY pair_id;",
                    (rid,),
                ).fetchall()
            }
            rows = conn.execute("SELECT * FROM pairs WHERE result_id = ? ORDER BY pair_id;", (rid,)).fetchall()
            return {
                "result_id": rid,
                "result_version": int(res["result_version"]),
                "pairs": [
                    {
                        "pair_id": r["pair_id"],
                        "input_a_id": r["input_a_id"],
                        "input_b_id": r["input_b_id"],
                        "input_a_name": inp_meta.get(str(r["input_a_id"]), {}).get("display_name", r["input_a_id"]),
                        "input_b_name": inp_meta.get(str(r["input_b_id"]), {}).get("display_name", r["input_b_id"]),
                        "input_a_relpath": inp_meta.get(str(r["input_a_id"]), {}).get("original_relpath", ""),
                        "input_b_relpath": inp_meta.get(str(r["input_b_id"]), {}).get("original_relpath", ""),
                        "input_a_format": inp_meta.get(str(r["input_a_id"]), {}).get("detected_format", ""),
                        "input_b_format": inp_meta.get(str(r["input_b_id"]), {}).get("detected_format", ""),
                        "input_a_units": int(inp_meta.get(str(r["input_a_id"]), {}).get("unit_count", 0)),
                        "input_b_units": int(inp_meta.get(str(r["input_b_id"]), {}).get("unit_count", 0)),
                        "evidence_count": ev_counts.get(str(r["pair_id"]), 0),
                        "is_undirected": bool(r["is_undirected"]),
                        "coverage": r["coverage"],
                        "outcome": r["outcome"],
                        "selected_units": int(r["selected_units"]),
                        "fully_checked_units": int(r["fully_checked_units"]),
                        "metrics": json.loads(r["metrics_json"] or "{}"),
                        "gaps": json.loads(r["gaps_json"] or "[]"),
                    }
                    for r in rows
                ],
            }

    @router.get("/projects/{pid}/results/{rid}/pairs/{pair_id}/evidence")
    def get_pair_evidence(
        pid: str,
        rid: str,
        pair_id: str,
        x_veridiff_user: str | None = Header(default=None),
    ) -> dict[str, Any]:
        user_id = _current_user(x_veridiff_user)
        _require_project_cap(pid, user_id, "read")
        _verify_result_corpus_auth(rid, user_id)
        with db.read_connection() as conn:
            res = conn.execute(
                "SELECT * FROM results WHERE result_id = ? AND project_id = ?;", (rid, pid)
            ).fetchone()
            if res is None:
                raise _api_error(404, "RESULT_NOT_FOUND", "Result not found")
            pair = conn.execute(
                "SELECT * FROM pairs WHERE pair_id = ? AND result_id = ?;", (pair_id, rid)
            ).fetchone()
            if pair is None:
                raise _api_error(404, "PAIR_NOT_FOUND", "Pair not found")
            ev_rows = conn.execute(
                "SELECT * FROM evidence WHERE pair_id = ? ORDER BY created_at, evidence_id;",
                (pair_id,),
            ).fetchall()
            evidence_out = []
            for e in ev_rows:
                ancs = conn.execute(
                    "SELECT * FROM anchors WHERE evidence_id = ? ORDER BY seq_order;",
                    (e["evidence_id"],),
                ).fetchall()
                evidence_out.append(
                    {
                        "evidence_id": e["evidence_id"],
                        "event_id": e["event_id"],
                        "parent_evidence_id": e["parent_evidence_id"],
                        "channel": e["channel"],
                        "type": e["evidence_type"],
                        "field": e["field_name"],
                        "old": e["old_text"],
                        "new": e["new_text"],
                        "explanation": e["explanation"],
                        "review_status": e["review_status"],
                        "review_version": int(e["review_version"]),
                        "anchors": [dict(a) for a in ancs],
                    }
                )
            return {
                "job_id": res["job_id"],
                "result_id": rid,
                "result_version": int(res["result_version"]),
                "pair_id": pair_id,
                "availability": res["availability"],
                "coverage": pair["coverage"],
                "outcome": pair["outcome"],
                "selected_units": int(pair["selected_units"]),
                "fully_checked_units": int(pair["fully_checked_units"]),
                "gaps": json.loads(pair["gaps_json"] or "[]"),
                "evidence": evidence_out,
                "next_cursor": None,
            }

    @router.get("/projects/{pid}/results/{rid}/pairs/{pair_id}/document")
    def get_pair_document(
        pid: str,
        rid: str,
        pair_id: str,
        x_veridiff_user: str | None = Header(default=None),
    ) -> dict[str, Any]:
        """Return ordered frozen units (text + visual availability) for Side A and Side B to power synced full-doc diff."""
        user_id = _current_user(x_veridiff_user)
        _require_project_cap(pid, user_id, "read")
        _verify_result_corpus_auth(rid, user_id)

        def _load_side(conn: sqlite3.Connection, input_id: str) -> dict[str, Any]:
            meta = conn.execute(
                """
                SELECT ji.input_id, ji.display_name, ji.original_relpath, b.detected_format
                FROM results r
                JOIN job_inputs ji ON ji.job_id = r.job_id
                JOIN blobs b ON b.blob_id = ji.blob_id
                WHERE r.project_id = ? AND r.result_id = ? AND ji.input_id = ?;
                """,
                (pid, rid, input_id),
            ).fetchone()
            if meta is None:
                raise _api_error(404, "INPUT_NOT_FOUND", "Job input not found in result")
            fmt = str(meta["detected_format"]).lower()
            unit_rows = conn.execute(
                """
                SELECT ru.unit_index, e.inline_text, e.geometry_json
                FROM result_units ru
                JOIN extractions e ON e.extraction_id = ru.extraction_id
                WHERE ru.result_id = ? AND ru.input_id = ?
                ORDER BY ru.unit_index;
                """,
                (rid, input_id),
            ).fetchall()
            units_out: list[dict[str, Any]] = []
            for ur in unit_rows:
                geom = json.loads(ur["geometry_json"] or "{}")
                has_vis = bool(geom.get("preview_relpath") or geom.get("visual_page") or fmt == "pdf")
                units_out.append(
                    {
                        "unit_index": int(ur["unit_index"]),
                        "text": ur["inline_text"] or "",
                        "has_visual": has_vis,
                        "display_width": geom.get("display_width"),
                        "display_height": geom.get("display_height"),
                    }
                )
            return {
                "input_id": str(meta["input_id"]),
                "display_name": str(meta["display_name"]),
                "original_relpath": str(meta["original_relpath"]),
                "detected_format": fmt,
                "units": units_out,
            }

        with db.read_connection() as conn:
            pair = conn.execute(
                "SELECT p.input_a_id, p.input_b_id FROM pairs p JOIN results r USING(result_id) "
                "WHERE p.pair_id = ? AND p.result_id = ? AND r.project_id = ?;",
                (pair_id, rid, pid),
            ).fetchone()
            if pair is None:
                raise _api_error(404, "PAIR_NOT_FOUND", "Pair not found")
            return {
                "result_id": rid,
                "pair_id": pair_id,
                "side_a": _load_side(conn, str(pair["input_a_id"])),
                "side_b": _load_side(conn, str(pair["input_b_id"])),
            }

    @router.get("/projects/{pid}/results/{rid}/pairs/{pair_id}/tables")
    def get_pair_tables(
        pid: str,
        rid: str,
        pair_id: str,
        align_mode: Literal["auto", "sequence", "key"] = Query(default="auto"),
        key_col: int | None = Query(default=None, ge=1, le=200),
        x_veridiff_user: str | None = Header(default=None),
    ) -> dict[str, Any]:
        """Return cell-level aligned table comparison grids (value + formula channels) for a pair."""
        user_id = _current_user(x_veridiff_user)
        _require_project_cap(pid, user_id, "read")
        _verify_result_corpus_auth(rid, user_id)

        def _load_sheets(conn: sqlite3.Connection, input_id: str) -> tuple[str, list[TableSheetGrid]]:
            meta = conn.execute(
                """
                SELECT ji.display_name
                FROM results r
                JOIN job_inputs ji ON ji.job_id = r.job_id
                WHERE r.project_id = ? AND r.result_id = ? AND ji.input_id = ?;
                """,
                (pid, rid, input_id),
            ).fetchone()
            if meta is None:
                raise _api_error(404, "INPUT_NOT_FOUND", "Job input not found in result")
            rows = conn.execute(
                """
                SELECT ru.unit_index, e.geometry_json
                FROM result_units ru
                JOIN extractions e ON e.extraction_id = ru.extraction_id
                WHERE ru.result_id = ? AND ru.input_id = ?
                ORDER BY ru.unit_index;
                """,
                (rid, input_id),
            ).fetchall()
            sheets: list[TableSheetGrid] = []
            for row in rows:
                geom = json.loads(row["geometry_json"] or "{}")
                raw_sheet = geom.get("table_sheet")
                if isinstance(raw_sheet, dict):
                    sheets.append(TableSheetGrid.from_dict(raw_sheet))
            return str(meta["display_name"]), sheets

        with db.read_connection() as conn:
            pair = conn.execute(
                "SELECT p.input_a_id, p.input_b_id FROM pairs p JOIN results r USING(result_id) "
                "WHERE p.pair_id = ? AND p.result_id = ? AND r.project_id = ?;",
                (pair_id, rid, pid),
            ).fetchone()
            if pair is None:
                raise _api_error(404, "PAIR_NOT_FOUND", "Pair not found")
            input_a_id = str(pair["input_a_id"])
            input_b_id = str(pair["input_b_id"])
            name_a, sheets_a = _load_sheets(conn, input_a_id)
            name_b, sheets_b = _load_sheets(conn, input_b_id)

        if not sheets_a and not sheets_b:
            return {
                "result_id": rid,
                "pair_id": pair_id,
                "side_a_name": name_a,
                "side_b_name": name_b,
                "has_tables": False,
                "summary": {
                    "sheets_compared": 0,
                    "sheets_only_a": [],
                    "sheets_only_b": [],
                    "changed_cells": 0,
                    "formula_only_changes": 0,
                    "added_rows": 0,
                    "deleted_rows": 0,
                    "total_table_events": 0,
                },
                "sheets": [],
            }

        _, tbl_summary, ui_sheets = compare_table_sheets(
            sheets_a,
            sheets_b,
            input_a_id=input_a_id,
            input_b_id=input_b_id,
            prefix=pair_id,
            key_col=key_col if align_mode == "key" else None,
            align_mode=align_mode,
        )
        return {
            "result_id": rid,
            "pair_id": pair_id,
            "side_a_name": name_a,
            "side_b_name": name_b,
            "has_tables": True,
            "summary": tbl_summary,
            "sheets": ui_sheets,
        }

    @router.get("/projects/{pid}/results/{rid}/inputs/{input_id}/thumbnail")
    def get_input_thumbnail(
        pid: str,
        rid: str,
        input_id: str,
        x_veridiff_user: str | None = Header(default=None),
    ) -> dict[str, Any]:
        """Return a lightweight <=320px PNG thumbnail data URI for the first frozen visual unit."""
        import io as _io

        from PIL import Image as _PilImage

        user_id = _current_user(x_veridiff_user)
        _require_project_cap(pid, user_id, "read")
        _verify_result_corpus_auth(rid, user_id)

        with db.read_connection() as conn:
            row = conn.execute(
                """
                SELECT ji.display_name, b.storage_relpath, b.detected_format,
                       ru.unit_index, e.geometry_json
                FROM results r
                JOIN job_inputs ji ON ji.job_id = r.job_id
                JOIN blobs b ON b.blob_id = ji.blob_id
                LEFT JOIN result_units ru ON ru.result_id = r.result_id AND ru.input_id = ji.input_id
                LEFT JOIN extractions e ON e.extraction_id = ru.extraction_id
                WHERE r.project_id = ? AND r.result_id = ? AND ji.input_id = ?
                ORDER BY ru.unit_index ASC
                LIMIT 1;
                """,
                (pid, rid, input_id),
            ).fetchone()
            if row is None:
                raise _api_error(404, "INPUT_NOT_FOUND", "Job input not found in result")

        fmt = str(row["detected_format"]).lower()
        unit_index = int(row["unit_index"] or 1)
        geom = json.loads(row["geometry_json"] or "{}")
        thumb_uri: str | None = None

        if geom.get("preview_relpath"):
            try:
                raw = store.read_relpath(str(geom["preview_relpath"]))
                with _PilImage.open(_io.BytesIO(raw)) as im:
                    im = im.convert("RGB")
                    im.thumbnail((320, 320))
                    buf = _io.BytesIO()
                    im.save(buf, format="PNG")
                    thumb_uri = "data:image/png;base64," + base64.b64encode(buf.getvalue()).decode("ascii")
            except OSError:
                thumb_uri = None
        elif fmt == "pdf":
            try:
                with runner._execution_lock, PdfAdapter(store.data_root / str(row["storage_relpath"])) as adp:
                    if 1 <= unit_index <= adp.page_count:
                        rend = adp.render_page(unit_index, dpi=72.0)
                        im = _PilImage.fromarray(rend.image_rgb)
                        im.thumbnail((320, 320))
                        buf = _io.BytesIO()
                        im.save(buf, format="PNG")
                        thumb_uri = "data:image/png;base64," + base64.b64encode(buf.getvalue()).decode("ascii")
            except (OSError, RuntimeError, ValueError):
                thumb_uri = None

        return {
            "input_id": input_id,
            "unit_index": unit_index,
            "detected_format": fmt,
            "display_name": str(row["display_name"]),
            "thumbnail_data_uri": thumb_uri,
        }

    def _frozen_unit(
        conn: sqlite3.Connection, pid: str, rid: str, input_id: str, unit_index: int
    ) -> sqlite3.Row:
        row = conn.execute(
            """
            SELECT ji.display_name, b.storage_relpath, b.detected_format,
                   e.extraction_id, e.inline_text, e.geometry_json
            FROM results r JOIN job_inputs ji ON ji.job_id = r.job_id
            JOIN blobs b ON b.blob_id = ji.blob_id
            LEFT JOIN result_units ru ON ru.result_id = r.result_id AND ru.input_id = ji.input_id
                AND ru.unit_index = ?
            LEFT JOIN extractions e ON e.extraction_id = ru.extraction_id
            WHERE r.project_id = ? AND r.result_id = ? AND ji.input_id = ?
            """,
            (unit_index, pid, rid, input_id),
        ).fetchone()
        if row is None:
            raise _api_error(404, "INPUT_NOT_FOUND", "Job input not found in result")
        if row["extraction_id"] is None:
            raise _api_error(404, "UNIT_NOT_FROZEN", "该结果未绑定此单元的提取记录，请按原配置重新核查")
        return row

    @router.get("/projects/{pid}/results/{rid}/inputs/{input_id}/units/{unit_index}/preview")
    def get_unit_preview(
        pid: str,
        rid: str,
        input_id: str,
        unit_index: int,
        view: Literal["original", "ocr", "plain"] = "original",
        x_veridiff_user: str | None = Header(default=None),
    ) -> dict[str, Any]:
        """Return rendered page PNG data URI (for PDF/image) or structured text for a unit (§6.1)."""
        user_id = _current_user(x_veridiff_user)
        _require_project_cap(pid, user_id, "read")
        _verify_result_corpus_auth(rid, user_id)

        with db.read_connection() as conn:
            inp = _frozen_unit(conn, pid, rid, input_id, unit_index)

        fmt = str(inp["detected_format"]).lower()
        geom = json.loads(inp["geometry_json"] or "{}")
        image_data_uri: str | None = None
        hidden = geom.get("ocr_hidden_annotations", [])
        if view == "ocr" and (fmt != "pdf" or not hidden):
            raise _api_error(422, "OCR_VIEW_UNAVAILABLE", "该页没有隐藏签章的识别底图")
        if view == "plain" and (fmt != "pdf" or not geom.get("annotation_pixels_changed")):
            raise _api_error(422, "PLAIN_VIEW_UNAVAILABLE", "该页没有可用的整页批注对照")

        if view == "original" and geom.get("preview_relpath"):
            try:
                raw_png = store.read_relpath(str(geom["preview_relpath"]))
                image_data_uri = "data:image/png;base64," + base64.b64encode(raw_png).decode(
                    "ascii"
                )
            except OSError:
                image_data_uri = None

        if view != "original" or (
            image_data_uri is None and fmt == "pdf" and not geom.get("visual_page")
        ):
            import io as _io

            from PIL import Image as _PilImage

            with (
                runner._execution_lock,
                PdfAdapter(store.data_root / str(inp["storage_relpath"])) as adp,
            ):
                if 1 <= unit_index <= adp.page_count:
                    if view == "ocr":
                        if adp.seal_annotations(unit_index) != hidden:
                            raise _api_error(409, "OCR_VIEW_MISMATCH", "签章批注与核查记录不一致")
                        adp.hide_seal_annotations(unit_index, hidden)
                    full_size = bool(geom.get("visual_page"))
                    rend = adp.render_page(
                        unit_index, dpi=150.0 if full_size else 120.0, draw_annots=view != "plain"
                    )
                    buf = _io.BytesIO()
                    im = _PilImage.fromarray(rend.image_rgb)
                    if not full_size:
                        im.thumbnail((960, 1400))
                    im.save(buf, format="PNG")
                    image_data_uri = "data:image/png;base64," + base64.b64encode(
                        buf.getvalue()
                    ).decode("ascii")
                    geom["display_width"] = rend.transforms.display_width
                    geom["display_height"] = rend.transforms.display_height

        return {
            "input_id": input_id,
            "unit_index": unit_index,
            "detected_format": fmt,
            "display_name": inp["display_name"],
            "image_data_uri": image_data_uri,
            "text": inp["inline_text"],
            "display_width": geom.get("display_width"),
            "display_height": geom.get("display_height"),
            "pdf_annotations": geom.get("pdf_annotations", []),
            "annotation_pixels_changed": geom.get("annotation_pixels_changed"),
            "view": view,
            "ocr_hidden_seals": len(hidden),
            "seal_blocks": [
                {"text": b["text"], "bbox": b.get("bbox")}
                for b in geom.get("blocks", [])
                if geom.get("seals_separated") and b.get("sub_type") == "seal"
            ],
        }

    @router.get("/projects/{pid}/results/{rid}/pairs/{pair_id}/visual")
    def get_pair_visual_artifact(
        pid: str,
        rid: str,
        pair_id: str,
        page_a: int = Query(..., ge=1),
        page_b: int = Query(..., ge=1),
        x_veridiff_user: str | None = Header(default=None),
    ) -> dict[str, Any]:
        """Compute or return persisted page registration/diff overlay keyed by (pair_id, page_a, page_b, digest) (§3.2 & §6.1)."""
        with runner._execution_lock:
            return _pair_overlay(pid, rid, pair_id, page_a, page_b, _current_user(x_veridiff_user))

    def _overlay_pixels(unit: sqlite3.Row, page: int):
        visual = json.loads(unit["geometry_json"] or "{}").get("visual_page")
        if visual:
            try:
                return read_pixels(store, VisualPage(**visual))
            except (OSError, ValueError) as exc:
                raise _api_error(422, "VISUAL_OVERLAY_UNAVAILABLE", "核查原图缺失或校验失败") from exc
        # 纯文本核查的 PDF 未保存像素，允许临时渲染已选页供人工复核。
        if unit["detected_format"] == "pdf":
            with PdfAdapter(store.data_root / unit["storage_relpath"]) as adapter:
                return adapter.render_page(page, dpi=150.0).image_rgb
        raise _api_error(422, "VISUAL_OVERLAY_UNAVAILABLE", "该单元没有可供叠图的物理页")

    def _pair_overlay(
        pid: str, rid: str, pair_id: str, page_a: int, page_b: int, user_id: str
    ) -> dict[str, Any]:
        proj = _require_project_cap(pid, user_id, "read")
        _verify_result_corpus_auth(rid, user_id)
        domain_id = str(proj["domain_id"])

        with db.read_connection() as conn:
            pair = conn.execute(
                "SELECT p.input_a_id, p.input_b_id FROM pairs p JOIN results r USING(result_id) "
                "WHERE p.pair_id = ? AND p.result_id = ? AND r.project_id = ?",
                (pair_id, rid, pid),
            ).fetchone()
            if pair is None:
                raise _api_error(404, "PAIR_NOT_FOUND", "Pair not found")
            inp_a = _frozen_unit(conn, pid, rid, pair["input_a_id"], page_a)
            inp_b = _frozen_unit(conn, pid, rid, pair["input_b_id"], page_b)

        visual_cfg_digest = sha256_canonical({"dpi": 150, "tolerance": 0, "affine_tol": 32, "v": 3})[:16]
        artifact_key = f"vis_{pair_id}_p{page_a}_p{page_b}_{visual_cfg_digest}"
        meta_rel = Path("domains") / domain_id / "artifacts" / artifact_key / "meta.json"
        png_rel = Path("domains") / domain_id / "artifacts" / artifact_key / "overlay.png"
        aligned_rel = Path("domains") / domain_id / "artifacts" / artifact_key / "aligned_b.png"

        aligned_b_bytes: bytes | None = None
        if (store.data_root / meta_rel).is_file() and (store.data_root / png_rel).is_file():
            meta = json.loads(store.read_relpath(meta_rel.as_posix()).decode("utf-8"))
            png_bytes = store.read_relpath(png_rel.as_posix())
            if (store.data_root / aligned_rel).is_file():
                aligned_b_bytes = store.read_relpath(aligned_rel.as_posix())
            cache_hit = True
        else:
            pixels_a = _overlay_pixels(inp_a, page_a)
            pixels_b = _overlay_pixels(inp_b, page_b)
            if pixels_a.shape != pixels_b.shape:
                reg_res = build_registered_visual_overlay(pixels_a, pixels_b, tolerance=32)
                if reg_res is None:
                    raise _api_error(422, "VISUAL_ALIGNMENT_UNCERTAIN", "两侧原图无法可靠配准，请并排复核")
                png_bytes = bytes(reg_res.pop("overlay_png_bytes"))  # type: ignore[arg-type]
                aligned_b_bytes = bytes(reg_res.pop("aligned_b_png_bytes"))  # type: ignore[arg-type]
                res = reg_res
            else:
                res = build_visual_diff_overlay(pixels_a, pixels_b, tolerance=0)
                png_bytes = bytes(res.pop("overlay_png_bytes"))  # type: ignore[arg-type]
            meta = {
                "pair_id": pair_id,
                "page_a": page_a,
                "page_b": page_b,
                "visual_config_digest": visual_cfg_digest,
                **res,
            }
            store.store_artifact(domain_id, artifact_key, "overlay.png", png_bytes)
            if aligned_b_bytes is not None:
                store.store_artifact(domain_id, artifact_key, "aligned_b.png", aligned_b_bytes)
            store.store_artifact(
                domain_id, artifact_key, "meta.json", json.dumps(meta, ensure_ascii=False).encode("utf-8")
            )
            cache_hit = False

        response: dict[str, Any] = {
            **meta,
            "cache_hit": cache_hit,
            "overlay_data_uri": "data:image/png;base64," + base64.b64encode(png_bytes).decode("ascii"),
        }
        if aligned_b_bytes is not None:
            response["aligned_b_data_uri"] = "data:image/png;base64," + base64.b64encode(
                aligned_b_bytes
            ).decode("ascii")
        return response

    @router.patch("/projects/{pid}/results/{rid}/evidence/{eid}/review")
    def review_evidence(
        pid: str,
        rid: str,
        eid: str,
        body: ReviewPatchBody,
        x_veridiff_user: str | None = Header(default=None),
        if_match: str | None = Header(default=None, alias="If-Match"),
    ) -> dict[str, Any]:
        user_id = _current_user(x_veridiff_user)
        _require_project_cap(pid, user_id, "review")
        if if_match is None:
            raise _api_error(412, "PRECONDITION_REQUIRED", "If-Match header with review_version is required")
        cleaned = if_match.strip().strip('"')
        if not cleaned.isdigit():
            raise _api_error(412, "INVALID_IF_MATCH", f"If-Match must be integer version, got {if_match!r}")
        expected_ver = int(cleaned)
        try:
            rev_id, new_ver = writer.append_review(
                evidence_id=eid,
                expected_review_version=expected_ver,
                operator_id=user_id,
                review_status=body.review_status,
                comment=body.comment,
            )
        except KeyError as exc:
            raise _api_error(404, "EVIDENCE_NOT_FOUND", str(exc)) from exc
        except ReviewVersionConflictError as exc:
            raise _api_error(412, "REVIEW_VERSION_CONFLICT", str(exc)) from exc
        return {
            "review_id": rev_id,
            "evidence_id": eid,
            "review_status": body.review_status,
            "review_version": new_ver,
        }

    @router.post("/projects/{pid}/results/{rid}/recalculate")
    def recalculate_result(
        pid: str,
        rid: str,
        body: RecalculateBody,
        x_veridiff_user: str | None = Header(default=None),
    ) -> dict[str, Any]:
        """Estimate minimal recomputation scope per §5.3."""
        _require_project_cap(pid, _current_user(x_veridiff_user), "execute")
        changed_keys = set(body.config_diff.keys())
        if changed_keys & {"ocr", "render_policy", "models"}:
            affected = ["EXTRACT", "MATCH", "FINALIZE"]
            reusable = []
        elif changed_keys & {"exclude_phrases", "matching", "scope"}:
            affected = ["MATCH", "FINALIZE"]
            reusable = ["EXTRACT", "OCR"]
        else:
            affected = ["FINALIZE"]
            reusable = ["EXTRACT", "OCR", "MATCH"]
        return {
            "parent_result_id": rid,
            "dry_run": body.dry_run,
            "affected_stages": affected,
            "reusable_stages": reusable,
        }

    @router.post("/projects/{pid}/results/{rid}/exports", status_code=202)
    def create_export(
        pid: str,
        rid: str,
        body: ExportCreateBody,
        x_veridiff_user: str | None = Header(default=None),
        idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
    ) -> dict[str, Any]:
        user_id = _current_user(x_veridiff_user)
        _verify_result_corpus_auth(rid, user_id)
        if body.format not in ("html", "json", "csv", "docx", "redline_docx"):
            raise _api_error(422, "UNSUPPORTED_EXPORT_FORMAT", f"Export format {body.format!r} not enabled")

        scope_key = f"{user_id}:{pid}:{rid}:export"
        with _operation_lock(scope_key, idempotency_key), publish_lock:
            proj = _require_project_cap(pid, user_id, "export")
            return _create_export(pid, rid, body, proj, user_id, scope_key, idempotency_key)

    def _create_export(
        pid: str, rid: str, body: ExportCreateBody, proj: dict[str, Any], user_id: str, scope_key: str, idempotency_key: str | None,
    ) -> dict[str, Any]:
        req_digest, cached_resp = _check_idempotency(scope_key, idempotency_key, body.model_dump())
        if cached_resp is not None:
            return cached_resp

        policy = body.to_redaction_policy()
        snapshot, cutoff_seq = build_export_snapshot(db, store, project_id=pid, result_id=rid, redaction=policy)
        if body.format == "html":
            raw_bytes = render_lazy_html_report(snapshot)
            ext = "html"
        elif body.format == "docx":
            raw_bytes = render_docx_evidence_report(snapshot)
            ext = "docx"
        elif body.format == "redline_docx":
            with db.read_connection() as conn:
                p_rows = conn.execute("SELECT * FROM pairs WHERE result_id = ?;", (rid,)).fetchall()
                if len(p_rows) != 1:
                    raise _api_error(422, "REDLINE_UNSUPPORTED", "redline_docx requires a single pair_diff result")
                inp_a = conn.execute(
                    "SELECT ji.selected_view, b.storage_relpath, b.detected_format FROM job_inputs ji JOIN blobs b ON ji.blob_id = b.blob_id WHERE ji.input_id = ?;",
                    (p_rows[0]["input_a_id"],),
                ).fetchone()
                inp_b = conn.execute(
                    "SELECT ji.selected_view, b.storage_relpath, b.detected_format FROM job_inputs ji JOIN blobs b ON ji.blob_id = b.blob_id WHERE ji.input_id = ?;",
                    (p_rows[0]["input_b_id"],),
                ).fetchone()
            if inp_a["detected_format"] != "docx" or inp_b["detected_format"] != "docx":
                raise _api_error(422, "REDLINE_UNSUPPORTED", "redline_docx requires DOCX on both sides (§6.3)")
            try:
                raw_bytes = generate_redline_docx(
                    store.read_relpath(str(inp_a["storage_relpath"])),
                    store.read_relpath(str(inp_b["storage_relpath"])),
                    target_view=str(inp_b["selected_view"] if inp_b["selected_view"] in ("original", "accepted") else "accepted"),
                    author=user_id,
                )
            except RedlineUnsupportedError as exc:
                raise _api_error(
                    422,
                    "REDLINE_UNSUPPORTED",
                    f"{exc} | locations={exc.locations}",
                ) from exc
            ext = "docx"
        elif body.format == "json":
            raw_bytes = render_json_report(snapshot)
            ext = "json"
        else:
            raw_bytes = render_csv_report(snapshot)
            ext = "csv"

        xid = new_id("exp")
        domain_id = str(proj["domain_id"])
        rel = Path("domains") / domain_id / "reports" / xid / f"report.{ext}"
        digest = store.write_atomic(store.data_root / rel, raw_bytes)
        now = utc_now_iso()
        with writer._lock, db.writer_transaction(critical=False) as conn:
            conn.execute(
                """
                INSERT INTO exports (
                    export_id, project_id, result_id, format, review_cutoff_seq, filter_json,
                    redaction_json, template_version, status, file_relpath, sha256, byte_length,
                    manifest_json, created_by, created_at
                ) VALUES (?, ?, ?, ?, ?, '{}', ?, ?, 'READY', ?, ?, ?, '{}', ?, ?);
                """,
                (
                    xid,
                    pid,
                    rid,
                    body.format,
                    cutoff_seq,
                    canonical_json(snapshot["redaction"]),
                    EXPORT_TEMPLATE_VERSION,
                    rel.as_posix(),
                    digest,
                    len(raw_bytes),
                    user_id,
                    now,
                ),
            )
        resp = {
            "export_id": xid,
            "status": "READY",
            "format": body.format,
            "review_cutoff_seq": cutoff_seq,
            "sha256": digest,
            "byte_length": len(raw_bytes),
            "download_url": f"/api/v1/projects/{pid}/exports/{xid}/download",
        }
        _save_idempotency(scope_key, idempotency_key, req_digest, 202, xid, resp)
        return resp

    @router.get("/projects/{pid}/results/{rid}/exports")
    def list_result_exports(
        pid: str,
        rid: str,
        x_veridiff_user: str | None = Header(default=None),
    ) -> dict[str, Any]:
        """List frozen offline exports generated for a result."""
        user_id = _current_user(x_veridiff_user)
        _require_project_cap(pid, user_id, "read")
        _verify_result_corpus_auth(rid, user_id)
        with db.read_connection() as conn:
            rows = conn.execute(
                """
                SELECT export_id, format, status, review_cutoff_seq, redaction_json,
                       template_version, byte_length, sha256, created_by, created_at
                FROM exports
                WHERE project_id = ? AND result_id = ?
                ORDER BY created_at DESC
                LIMIT 30;
                """,
                (pid, rid),
            ).fetchall()
        exports_out = []
        for row in rows:
            xid = str(row["export_id"])
            exports_out.append(
                {
                    "export_id": xid,
                    "format": str(row["format"]),
                    "status": str(row["status"]),
                    "review_cutoff_seq": int(row["review_cutoff_seq"]),
                    "redaction": json.loads(row["redaction_json"] or "{}"),
                    "template_version": str(row["template_version"]),
                    "byte_length": int(row["byte_length"] or 0),
                    "sha256": str(row["sha256"] or ""),
                    "created_by": str(row["created_by"]),
                    "created_at": str(row["created_at"]),
                    "download_url": f"/api/v1/projects/{pid}/exports/{xid}/download",
                }
            )
        return {"project_id": pid, "result_id": rid, "exports": exports_out}

    @router.get("/projects/{pid}/exports/{xid}")
    def get_export(
        pid: str,
        xid: str,
        x_veridiff_user: str | None = Header(default=None),
    ) -> dict[str, Any]:
        _require_project_cap(pid, _current_user(x_veridiff_user), "export")
        with db.read_connection() as conn:
            row = conn.execute(
                "SELECT * FROM exports WHERE export_id = ? AND project_id = ?;", (xid, pid)
            ).fetchone()
            if row is None:
                raise _api_error(404, "EXPORT_NOT_FOUND", "Export not found")
            return dict(row)

    @router.get("/projects/{pid}/exports/{xid}/download")
    def download_export(
        pid: str,
        xid: str,
        inline: bool = Query(default=False),
        x_veridiff_user: str | None = Header(default=None),
    ) -> Response:
        user_id = _current_user(x_veridiff_user)
        _require_project_cap(pid, user_id, "export")
        with db.read_connection() as conn:
            row = conn.execute(
                "SELECT * FROM exports WHERE export_id = ? AND project_id = ?;", (xid, pid)
            ).fetchone()
            if row is None or row["status"] != "READY":
                raise _api_error(404, "EXPORT_NOT_READY", "Export not available")
        _verify_result_corpus_auth(str(row["result_id"]), user_id)
        content = store.read_relpath(str(row["file_relpath"]))
        fmt = str(row["format"])
        media = {
            "html": "text/html; charset=utf-8",
            "docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
            "redline_docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
            "json": "application/json; charset=utf-8",
            "csv": "text/csv; charset=utf-8",
        }.get(fmt, "application/octet-stream")
        ext = "docx" if fmt in ("docx", "redline_docx") else fmt
        disp_type = "inline" if (inline and fmt == "html") else "attachment"
        safe_rid = str(row["result_id"])
        filename = f"VeriDiff_{safe_rid}_{fmt}.{ext}"
        headers = {"Content-Disposition": f'{disp_type}; filename="{filename}"'}
        return Response(content=content, media_type=media, headers=headers)

    @router.post("/corpora", status_code=201)
    def api_create_corpus(
        body: CorpusCreateBody,
        x_veridiff_user: str | None = Header(default=None),
    ) -> dict[str, Any]:
        return create_corpus(
            db,
            writer,
            name=body.name,
            description=body.description,
            retention_days=body.retention_days,
            operator_id=_current_user(x_veridiff_user),
        )

    @router.put("/corpora/{cid}/members/{uid}")
    def api_grant_corpus_member(
        cid: str,
        uid: str,
        body: MemberGrantBody,
        x_veridiff_user: str | None = Header(default=None),
    ) -> dict[str, Any]:
        try:
            require_corpus_cap(db, cid, _current_user(x_veridiff_user), "admin")
        except KeyError as exc:
            raise _api_error(404, "CORPUS_NOT_FOUND", str(exc)) from exc
        except CorpusAuthError as exc:
            raise _api_error(403, "CORPUS_FORBIDDEN", str(exc)) from exc
        grant_corpus_member(
            db, writer, corpus_id=cid, user_id=uid, capabilities=body.capabilities, expires_at=body.expires_at
        )
        return {"corpus_id": cid, "user_id": uid, "capabilities": body.capabilities}

    @router.delete("/corpora/{cid}/members/{uid}", status_code=204)
    def api_revoke_corpus_member(
        cid: str,
        uid: str,
        x_veridiff_user: str | None = Header(default=None),
    ) -> Response:
        try:
            require_corpus_cap(db, cid, _current_user(x_veridiff_user), "admin")
        except KeyError as exc:
            raise _api_error(404, "CORPUS_NOT_FOUND", str(exc)) from exc
        except CorpusAuthError as exc:
            raise _api_error(403, "CORPUS_FORBIDDEN", str(exc)) from exc
        revoke_corpus_member(db, writer, corpus_id=cid, user_id=uid)
        return Response(status_code=204)

    @router.post("/corpora/{cid}/versions", status_code=201)
    def api_publish_corpus_version(
        cid: str,
        body: CorpusVersionPublishBody,
        x_veridiff_user: str | None = Header(default=None),
        idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
    ) -> dict[str, Any]:
        """Publish immutable corpus version: checks BOTH source project auth AND target corpus write auth (§6.1)."""
        user_id = _current_user(x_veridiff_user)
        _require_project_cap(body.source_project_id, user_id, "admin")
        scope_key = f"{user_id}:{cid}:publish_version"
        with _operation_lock(scope_key, idempotency_key):
            return _publish_version(cid, body, user_id, scope_key, idempotency_key)

    def _publish_version(
        cid: str, body: CorpusVersionPublishBody, user_id: str, scope_key: str, idempotency_key: str | None,
    ) -> dict[str, Any]:
        req_digest, cached_resp = _check_idempotency(scope_key, idempotency_key, body.model_dump())
        if cached_resp is not None:
            return cached_resp
        try:
            resp = publish_corpus_version(
                db,
                store,
                writer,
                corpus_id=cid,
                source_project_id=body.source_project_id,
                project_file_ids=body.project_file_ids,
                source_license_ref=body.source_license_ref,
                operator_id=user_id,
            )
        except KeyError as exc:
            raise _api_error(404, "CORPUS_NOT_FOUND", str(exc)) from exc
        except CorpusAuthError as exc:
            raise _api_error(403, "CORPUS_FORBIDDEN", str(exc)) from exc
        except ValueError as exc:
            raise _api_error(422, "INVALID_CORPUS_ENTRY", str(exc)) from exc
        _save_idempotency(scope_key, idempotency_key, req_digest, 201, str(resp["corpus_version_id"]), resp)
        return resp

    @router.get("/corpora/{cid}/versions")
    def api_list_corpus_versions(
        cid: str,
        x_veridiff_user: str | None = Header(default=None),
    ) -> dict[str, Any]:
        try:
            versions = list_corpus_versions(db, cid, _current_user(x_veridiff_user))
        except KeyError as exc:
            raise _api_error(404, "CORPUS_NOT_FOUND", str(exc)) from exc
        except CorpusAuthError as exc:
            raise _api_error(403, "CORPUS_FORBIDDEN", str(exc)) from exc
        return {"corpus_id": cid, "versions": versions}

    @router.delete("/corpora/{cid}/versions/{cv_id}", status_code=204)
    def api_revoke_corpus_version(
        cid: str,
        cv_id: str,
        x_veridiff_user: str | None = Header(default=None),
    ) -> Response:
        try:
            require_corpus_cap(db, cid, _current_user(x_veridiff_user), "admin")
        except KeyError as exc:
            raise _api_error(404, "CORPUS_NOT_FOUND", str(exc)) from exc
        except CorpusAuthError as exc:
            raise _api_error(403, "CORPUS_FORBIDDEN", str(exc)) from exc
        revoke_corpus_version(db, writer, corpus_version_id=cv_id)
        return Response(status_code=204)

    @router.post("/projects/{pid}/cleanup-plan")
    def plan_project_cleanup(
        pid: str,
        x_veridiff_user: str | None = Header(default=None),
    ) -> dict[str, Any]:
        user_id = _current_user(x_veridiff_user)
        _require_project_cap(pid, user_id, "cleanup")
        return create_cleanup_plan(db, writer, project_id=pid, operator_id=user_id)

    @router.delete("/projects/{pid}", status_code=202)
    def delete_project_with_cleanup(
        pid: str,
        plan_version: int = Query(..., ge=1),
        x_veridiff_user: str | None = Header(default=None),
    ) -> dict[str, Any]:
        user_id = _current_user(x_veridiff_user)
        _require_project_cap(pid, user_id, "cleanup")
        try:
            with runner._execution_lock, publish_lock:
                return execute_cleanup_plan(
                    db, store, writer, project_id=pid, plan_version=plan_version, operator_id=user_id
                )
        except ValueError as exc:
            raise _api_error(409, "CLEANUP_PLAN_MISMATCH", str(exc)) from exc

    @router.get("/cleanups/{cleanup_id}")
    def get_cleanup_receipt(
        cleanup_id: str,
        x_veridiff_user: str | None = Header(default=None),
    ) -> dict[str, Any]:
        """Audit-restricted cleanup receipt reader (§6.1 & §7.2)."""
        user_id = _current_user(x_veridiff_user)
        with db.read_connection() as conn:
            row = conn.execute(
                "SELECT * FROM cleanups WHERE cleanup_id = ?;", (cleanup_id,)
            ).fetchone()
            if row is None:
                raise _api_error(404, "CLEANUP_NOT_FOUND", "Cleanup record not found")
            # Operator who executed cleanup or member with cleanup/admin capability may read receipt
            if row["operator_id"] != user_id:
                mem = conn.execute(
                    "SELECT capabilities_json FROM members WHERE project_id = ? AND user_id = ?;",
                    (row["project_id"], user_id),
                ).fetchone()
                caps = set(json.loads(mem["capabilities_json"] or "[]")) if mem else set()
                if not (caps & {"cleanup", "admin"}):
                    raise _api_error(403, "AUDIT_PERMISSION_REQUIRED", "Cleanup receipt requires audit permission")
            return {
                "cleanup_id": row["cleanup_id"],
                "project_id": row["project_id"],
                "plan_version": int(row["plan_version"]),
                "status": row["status"],
                "plan": json.loads(row["plan_json"] or "{}"),
                "receipt": json.loads(row["receipt_json"] or "{}"),
                "operator_id": row["operator_id"],
                "created_at": row["created_at"],
                "completed_at": row["completed_at"],
            }

    return router
