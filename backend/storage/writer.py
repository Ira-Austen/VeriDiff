"""Single-writer persistence layer, canonical cache keys, and epoch-fenced commits (§5.2–5.4)."""

from __future__ import annotations

import hashlib
import json
import threading
import uuid
from typing import Any

from backend.storage.db import DatabaseManager, utc_now_iso


class EpochMismatchError(RuntimeError):
    """Raised when a stale worker attempts to commit under an expired run_epoch (§5.4)."""


class ReviewVersionConflictError(RuntimeError):
    """Raised when If-Match review_version does not match current evidence version (HTTP 412)."""


def canonical_json(obj: Any) -> str:
    """Deterministic JSON serialization for cache keys and digests (§5.3)."""
    return json.dumps(obj, sort_keys=True, ensure_ascii=False, separators=(",", ":"))


def sha256_canonical(obj: Any) -> str:
    return hashlib.sha256(canonical_json(obj).encode("utf-8")).hexdigest()


def build_native_key(
    *,
    domain_id: str,
    blob_id: str,
    unit_locator: str,
    adapter_digest: str,
    view: str,
    render_policy_digest: str,
) -> str:
    return sha256_canonical(
        {
            "v": 1,
            "kind": "native_key",
            "domain_id": domain_id,
            "blob_id": blob_id,
            "unit_locator": unit_locator,
            "adapter_digest": adapter_digest,
            "view": view,
            "render_policy_digest": render_policy_digest,
        }
    )


def build_ocr_key(*, domain_id: str, input_digest: str, pipeline_digest: str) -> str:
    return sha256_canonical(
        {
            "v": 1,
            "kind": "ocr_key",
            "domain_id": domain_id,
            "input_digest": input_digest,
            "pipeline_digest": pipeline_digest,
        }
    )


def build_feature_key(
    *, domain_id: str, extraction_id: str, feature_kind: str, feature_config_digest: str
) -> str:
    return sha256_canonical(
        {
            "v": 1,
            "kind": "feature_key",
            "domain_id": domain_id,
            "extraction_id": extraction_id,
            "feature_kind": feature_kind,
            "feature_config_digest": feature_config_digest,
        }
    )


def new_id(prefix: str) -> str:
    return f"{prefix}_{uuid.uuid4().hex[:16]}"


class SingleWriter:
    """Thread-serialized single-writer coordinator over DatabaseManager."""

    def __init__(self, db: DatabaseManager) -> None:
        self.db = db
        self._lock = threading.Lock()

    def create_domain(self, name: str, *, domain_id: str | None = None, retention_days: int = 90) -> str:
        did = domain_id or new_id("dom")
        now = utc_now_iso()
        with self._lock, self.db.writer_transaction(critical=True) as conn:
            conn.execute(
                """
                INSERT INTO domains (domain_id, name, policy_version, retention_days, status, created_at, updated_at)
                VALUES (?, ?, 1, ?, 'ACTIVE', ?, ?);
                """,
                (did, name, retention_days, now, now),
            )
        return did

    def create_project(
        self,
        *,
        domain_id: str,
        name: str,
        description: str = "",
        retention_days: int = 90,
        project_id: str | None = None,
    ) -> str:
        pid = project_id or new_id("prj")
        now = utc_now_iso()
        with self._lock, self.db.writer_transaction(critical=True) as conn:
            conn.execute(
                """
                INSERT INTO projects (
                    project_id, domain_id, name, description, retention_days, status, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, 'ACTIVE', ?, ?);
                """,
                (pid, domain_id, name, description, retention_days, now, now),
            )
        return pid

    def grant_member(
        self,
        *,
        project_id: str,
        user_id: str,
        capabilities: list[str],
        expires_at: str | None = None,
    ) -> str:
        mid = new_id("mem")
        now = utc_now_iso()
        with self._lock, self.db.writer_transaction(critical=True) as conn:
            conn.execute(
                """
                INSERT INTO members (
                    member_id, project_id, user_id, capabilities_json, expires_at, revoked_at,
                    policy_version, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, NULL, 1, ?, ?)
                ON CONFLICT(project_id, user_id) DO UPDATE SET
                    capabilities_json = excluded.capabilities_json,
                    expires_at = excluded.expires_at,
                    revoked_at = NULL,
                    policy_version = members.policy_version + 1,
                    updated_at = excluded.updated_at;
                """,
                (mid, project_id, user_id, canonical_json(sorted(set(capabilities))), expires_at, now, now),
            )
            row = conn.execute(
                "SELECT member_id FROM members WHERE project_id = ? AND user_id = ?;",
                (project_id, user_id),
            ).fetchone()
            return str(row["member_id"])

    def upsert_blob(
        self,
        *,
        domain_id: str,
        sha256: str,
        byte_length: int,
        detected_format: str,
        storage_relpath: str,
        mime_type: str = "application/octet-stream",
    ) -> str:
        now = utc_now_iso()
        bid = new_id("blb")
        with self._lock, self.db.writer_transaction(critical=False) as conn:
            existing = conn.execute(
                "SELECT blob_id FROM blobs WHERE domain_id = ? AND sha256 = ? AND byte_length = ?;",
                (domain_id, sha256, byte_length),
            ).fetchone()
            if existing is not None:
                return str(existing["blob_id"])
            conn.execute(
                """
                INSERT INTO blobs (
                    blob_id, domain_id, sha256, byte_length, detected_format, mime_type,
                    storage_relpath, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?);
                """,
                (bid, domain_id, sha256, byte_length, detected_format, mime_type, storage_relpath, now),
            )
        return bid

    def add_project_file(
        self,
        *,
        project_id: str,
        blob_id: str,
        original_relpath: str,
        display_name: str,
        role: str = "target",
        folder_group: str | None = None,
        default_scope: dict[str, Any] | None = None,
        project_file_id: str | None = None,
        upload_id: str | None = None,
    ) -> str:
        fid = project_file_id or new_id("pf")
        now = utc_now_iso()
        normalized = original_relpath.replace("\\", "/").strip("/")
        with self._lock, self.db.writer_transaction(critical=False) as conn:
            conn.execute(
                """
                INSERT INTO project_files (
                    project_file_id, project_id, blob_id, original_relpath, normalized_relpath,
                    display_name, role, folder_group, default_scope_json, status, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'ACTIVE', ?, ?);
                """,
                (
                    fid,
                    project_id,
                    blob_id,
                    original_relpath,
                    normalized,
                    display_name,
                    role,
                    folder_group,
                    canonical_json(default_scope or {}),
                    now,
                    now,
                ),
            )
            if upload_id:
                updated = conn.execute(
                    "UPDATE upload_sessions SET status = 'COMPLETED', project_file_id = ?, updated_at = ? "
                    "WHERE upload_id = ? AND project_id = ? AND status = 'OPEN'",
                    (fid, now, upload_id, project_id),
                )
                if not updated.rowcount:
                    raise RuntimeError("上传已结束")
        return fid

    def upsert_unit(
        self,
        *,
        blob_id: str,
        enumerator_version: str,
        unit_kind: str,
        unit_index: int,
        unit_locator: str,
        metadata: dict[str, Any] | None = None,
    ) -> str:
        uid = new_id("unt")
        now = utc_now_iso()
        with self._lock, self.db.writer_transaction(critical=False) as conn:
            row = conn.execute(
                "SELECT unit_id FROM units WHERE blob_id = ? AND enumerator_version = ? AND unit_locator = ?;",
                (blob_id, enumerator_version, unit_locator),
            ).fetchone()
            if row is not None:
                return str(row["unit_id"])
            conn.execute(
                """
                INSERT INTO units (
                    unit_id, blob_id, enumerator_version, unit_kind, unit_index,
                    unit_locator, metadata_json, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?);
                """,
                (uid, blob_id, enumerator_version, unit_kind, unit_index, unit_locator, canonical_json(metadata or {}), now),
            )
        return uid

    def save_extraction(
        self,
        *,
        domain_id: str,
        unit_id: str,
        native_key: str,
        adapter_digest: str,
        view: str,
        render_policy_digest: str,
        source_kind: str,
        inline_text: str | None,
        status: str,
        geometry: dict[str, Any] | None = None,
        transforms: dict[str, Any] | None = None,
        region_inventory: list[dict[str, Any]] | None = None,
        gap_reason: str | None = None,
        text_artifact_relpath: str | None = None,
    ) -> str:
        eid = new_id("ext")
        now = utc_now_iso()
        char_count = len(inline_text) if inline_text is not None else 0
        with self._lock, self.db.writer_transaction(critical=False) as conn:
            existing = conn.execute(
                "SELECT extraction_id FROM extractions WHERE domain_id = ? AND native_key = ?;",
                (domain_id, native_key),
            ).fetchone()
            if existing is not None:
                return str(existing["extraction_id"])
            conn.execute(
                """
                INSERT INTO extractions (
                    extraction_id, domain_id, unit_id, native_key, adapter_digest, view,
                    render_policy_digest, source_kind, inline_text, text_artifact_relpath,
                    char_count, geometry_json, transforms_json, region_inventory_json,
                    status, gap_reason, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?);
                """,
                (
                    eid,
                    domain_id,
                    unit_id,
                    native_key,
                    adapter_digest,
                    view,
                    render_policy_digest,
                    source_kind,
                    inline_text,
                    text_artifact_relpath,
                    char_count,
                    canonical_json(geometry or {}),
                    canonical_json(transforms or {}),
                    canonical_json(region_inventory or []),
                    status,
                    gap_reason,
                    now,
                ),
            )
        return eid

    def save_ocr_result(
        self,
        *,
        domain_id: str,
        input_digest: str,
        pipeline_digest: str,
        input_width: int,
        input_height: int,
        det_tensor_height: int | None,
        det_tensor_width: int | None,
        lines: list[dict[str, Any]],
        backend_info: dict[str, Any] | None = None,
        artifact_relpath: str | None = None,
    ) -> str:
        ocr_key = build_ocr_key(
            domain_id=domain_id,
            input_digest=input_digest,
            pipeline_digest=pipeline_digest,
        )
        oid = new_id("ocr")
        now = utc_now_iso()
        with self._lock, self.db.writer_transaction(critical=False) as conn:
            existing = conn.execute(
                "SELECT ocr_result_id FROM ocr_results WHERE domain_id = ? AND ocr_key = ?;",
                (domain_id, ocr_key),
            ).fetchone()
            if existing is not None:
                return str(existing["ocr_result_id"])
            conn.execute(
                """
                INSERT INTO ocr_results (
                    ocr_result_id, domain_id, ocr_key, input_digest, pipeline_digest,
                    input_width, input_height, det_tensor_height, det_tensor_width,
                    lines_json, artifact_relpath, backend_info_json, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?);
                """,
                (
                    oid,
                    domain_id,
                    ocr_key,
                    input_digest,
                    pipeline_digest,
                    input_width,
                    input_height,
                    det_tensor_height,
                    det_tensor_width,
                    canonical_json(lines),
                    artifact_relpath,
                    canonical_json(backend_info or {}),
                    now,
                ),
            )
        return oid

    def lookup_ocr_result(
        self, *, domain_id: str, input_digest: str, pipeline_digest: str
    ) -> dict[str, Any] | None:
        ocr_key = build_ocr_key(
            domain_id=domain_id,
            input_digest=input_digest,
            pipeline_digest=pipeline_digest,
        )
        with self.db.read_connection() as conn:
            row = conn.execute(
                "SELECT * FROM ocr_results WHERE domain_id = ? AND ocr_key = ?;",
                (domain_id, ocr_key),
            ).fetchone()
            return dict(row) if row is not None else None

    def create_job(
        self,
        *,
        project_id: str,
        compare_mode: str,
        profile_id: str,
        profile_version: int,
        quality_tier: str,
        frozen_config: dict[str, Any],
        required_channels: list[str],
        inputs: list[dict[str, Any]],
        created_by: str,
        pairing_version: int | None = None,
        corpus_version_id: str | None = None,
        job_id: str | None = None,
        idempotency: tuple[str, str, str] | None = None,
    ) -> tuple[str, list[str]]:
        jid = job_id or new_id("job")
        now = utc_now_iso()
        config_digest = sha256_canonical(frozen_config)
        input_ids: list[str] = []
        with self._lock, self.db.writer_transaction(critical=False) as conn:
            conn.execute(
                """
                INSERT INTO jobs (
                    job_id, project_id, compare_mode, profile_id, profile_version, quality_tier,
                    frozen_config_json, config_digest, required_channels_json, pairing_version,
                    corpus_version_id, run_epoch, status, stage, created_by, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1, 'QUEUED', 'INVENTORY', ?, ?, ?);
                """,
                (
                    jid,
                    project_id,
                    compare_mode,
                    profile_id,
                    profile_version,
                    quality_tier,
                    canonical_json(frozen_config),
                    config_digest,
                    canonical_json(required_channels),
                    pairing_version,
                    corpus_version_id,
                    created_by,
                    now,
                    now,
                ),
            )
            for inp in inputs:
                iid = inp.get("input_id") or new_id("in")
                input_ids.append(iid)
                conn.execute(
                    """
                    INSERT INTO job_inputs (
                        input_id, job_id, source_kind, project_file_id, corpus_entry_id,
                        blob_id, role, folder_group, scope_json, selected_view,
                        display_name, original_relpath, created_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?);
                    """,
                    (
                        iid,
                        jid,
                        inp["source_kind"],
                        inp.get("project_file_id"),
                        inp.get("corpus_entry_id"),
                        inp["blob_id"],
                        inp["role"],
                        inp.get("folder_group"),
                        canonical_json(inp.get("scope") or {}),
                        inp.get("selected_view", "default"),
                        inp["display_name"],
                        inp["original_relpath"],
                        now,
                    ),
                )
            if idempotency:
                # 任务与幂等键同事务发布，进程中断后可依据资源 ID 重放。
                conn.execute(
                    "INSERT INTO idempotency_keys (scope_key, idempotency_key, request_digest, "
                    "response_status, resource_id, response_json, created_at) VALUES (?, ?, ?, 202, ?, '{}', ?)",
                    (*idempotency, jid, now),
                )
        return jid, input_ids

    def commit_work_item(
        self,
        *,
        job_id: str,
        run_epoch: int,
        stage: str,
        scope_key: str,
        config_digest: str,
        pipeline_digest: str,
        status: str = "COMMITTED",
        artifact_relpath: str | None = None,
        artifact_digest: str | None = None,
        elapsed_ms: float | None = None,
        event_payload: dict[str, Any] | None = None,
    ) -> int:
        """Atomically fence run_epoch, upsert idempotent work item, and append job event (§5.4)."""
        now = utc_now_iso()
        wid = new_id("wi")
        with self._lock, self.db.writer_transaction(critical=False) as conn:
            job = conn.execute(
                "SELECT run_epoch, status, stage FROM jobs WHERE job_id = ?;", (job_id,)
            ).fetchone()
            if job is None:
                raise KeyError(f"Job not found: {job_id}")
            if job["run_epoch"] != run_epoch or job["status"] != "RUNNING" or job["stage"] != stage:
                raise EpochMismatchError(f"任务状态、阶段或代次已变更 {job_id}")

            conn.execute(
                """
                INSERT INTO work_items (
                    work_item_id, job_id, stage, scope_key, config_digest, attempt_no, run_epoch,
                    pipeline_digest, artifact_relpath, artifact_digest, status, elapsed_ms, updated_at
                ) VALUES (?, ?, ?, ?, ?, 1, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(job_id, stage, scope_key, config_digest) DO UPDATE SET
                    attempt_no = work_items.attempt_no + 1,
                    run_epoch = excluded.run_epoch,
                    pipeline_digest = excluded.pipeline_digest,
                    artifact_relpath = excluded.artifact_relpath,
                    artifact_digest = excluded.artifact_digest,
                    status = excluded.status,
                    elapsed_ms = excluded.elapsed_ms,
                    updated_at = excluded.updated_at;
                """,
                (
                    wid,
                    job_id,
                    stage,
                    scope_key,
                    config_digest,
                    run_epoch,
                    pipeline_digest,
                    artifact_relpath,
                    artifact_digest,
                    status,
                    elapsed_ms,
                    now,
                ),
            )
            seq_row = conn.execute(
                "SELECT COALESCE(MAX(event_seq), 0) AS max_seq FROM job_events WHERE job_id = ?;",
                (job_id,),
            ).fetchone()
            next_seq = int(seq_row["max_seq"]) + 1
            conn.execute(
                """
                INSERT INTO job_events (job_id, event_seq, run_epoch, stage, event_type, payload_json, created_at)
                VALUES (?, ?, ?, ?, 'WORK_ITEM_COMMITTED', ?, ?);
                """,
                (job_id, next_seq, run_epoch, stage, canonical_json(event_payload or {"scope_key": scope_key}), now),
            )
            return next_seq

    def freeze_result(
        self,
        *,
        job_id: str,
        project_id: str,
        run_epoch: int,
        coverage: str,
        outcome: str,
        selected_units: int,
        fully_checked_units: int,
        gaps: list[dict[str, Any]],
        summary: dict[str, Any],
        pairs: list[dict[str, Any]],
        actual_backend: dict[str, Any] | None = None,
        unit_extractions: dict[str, dict[int, str]] | None = None,
    ) -> str:
        """Freeze a FINAL result under synchronous=FULL (§5.4)."""
        rid = new_id("res")
        now = utc_now_iso()
        with self._lock, self.db.writer_transaction(critical=True) as conn:
            job = conn.execute(
                "SELECT run_epoch, status, stage FROM jobs WHERE job_id = ? AND project_id = ?;",
                (job_id, project_id),
            ).fetchone()
            if job is None:
                raise KeyError(f"Job not found: {job_id}")
            if int(job["run_epoch"]) != run_epoch:
                raise EpochMismatchError(f"Stale run_epoch {run_epoch} on freeze for {job_id}")
            if job["status"] != "RUNNING" or job["stage"] != "FINALIZE":
                raise EpochMismatchError(f"任务未进入结果冻结阶段 {job_id}")

            conn.execute(
                """
                INSERT INTO results (
                    result_id, job_id, project_id, result_version, availability, coverage, outcome,
                    selected_units, fully_checked_units, gaps_json, summary_json, actual_backend_json,
                    status, frozen_at
                ) VALUES (?, ?, ?, 1, 'FINAL', ?, ?, ?, ?, ?, ?, ?, 'ACTIVE', ?);
                """,
                (
                    rid,
                    job_id,
                    project_id,
                    coverage,
                    outcome,
                    selected_units,
                    fully_checked_units,
                    canonical_json(gaps),
                    canonical_json(summary),
                    canonical_json(actual_backend or {}),
                    now,
                ),
            )

            bindings = unit_extractions or {}
            conn.executemany(
                "INSERT INTO result_units (result_id, input_id, unit_index, extraction_id) VALUES (?, ?, ?, ?)",
                ((rid, iid, index, eid) for iid, units in bindings.items() for index, eid in units.items()),
            )
            for pair in pairs:
                pair_id = pair.get("pair_id") or new_id("pair")
                conn.execute(
                    """
                    INSERT INTO pairs (
                        pair_id, result_id, input_a_id, input_b_id, is_undirected,
                        coverage, outcome, selected_units, fully_checked_units, metrics_json, gaps_json
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?);
                    """,
                    (
                        pair_id,
                        rid,
                        pair["input_a_id"],
                        pair["input_b_id"],
                        1 if pair.get("is_undirected") else 0,
                        pair["coverage"],
                        pair["outcome"],
                        pair.get("selected_units", 0),
                        pair.get("fully_checked_units", 0),
                        canonical_json(pair.get("metrics") or {}),
                        canonical_json(pair.get("gaps") or []),
                    ),
                )
                for ev in pair.get("evidence", []):
                    ev_id = ev.get("evidence_id") or new_id("ev")
                    conn.execute(
                        """
                        INSERT INTO evidence (
                            evidence_id, pair_id, event_id, parent_evidence_id, channel, evidence_type,
                            field_name, old_text, new_text, source_info_json, confidence, explanation,
                            review_status, review_version, created_at
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'PENDING', 1, ?);
                        """,
                        (
                            ev_id,
                            pair_id,
                            ev["event_id"],
                            ev.get("parent_evidence_id"),
                            ev["channel"],
                            ev["evidence_type"],
                            ev.get("field_name"),
                            ev.get("old_text"),
                            ev.get("new_text"),
                            canonical_json(ev.get("source_info") or {}),
                            ev.get("confidence"),
                            ev.get("explanation", ""),
                            now,
                        ),
                    )
                    for idx, anc in enumerate(ev.get("anchors", [])):
                        anc_id = anc.get("anchor_id") or new_id("anc")
                        conn.execute(
                            """
                            INSERT INTO anchors (
                                anchor_id, evidence_id, side, input_id, extraction_id, unit_index,
                                char_start, char_end, utf16_start, utf16_end, granularity,
                                polygon_json, logical_path, seq_order
                            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?);
                            """,
                            (
                                anc_id,
                                ev_id,
                                anc["side"],
                                anc["input_id"],
                                bindings.get(anc["input_id"], {}).get(anc.get("unit_index"), anc.get("extraction_id")),
                                anc.get("unit_index"),
                                anc.get("char_start"),
                                anc.get("char_end"),
                                anc.get("utf16_start"),
                                anc.get("utf16_end"),
                                anc["granularity"],
                                canonical_json(anc["polygon"]) if anc.get("polygon") is not None else None,
                                anc.get("logical_path"),
                                anc.get("seq_order", idx),
                            ),
                        )

            conn.execute(
                "UPDATE jobs SET status = 'SUCCEEDED', stage = 'FINALIZE', finished_at = ?, updated_at = ? WHERE job_id = ?;",
                (now, now, job_id),
            )
        return rid

    def append_review(
        self,
        *,
        evidence_id: str,
        expected_review_version: int,
        operator_id: str,
        review_status: str,
        comment: str = "",
    ) -> tuple[str, int]:
        """Append an auditable review record with optimistic concurrency control (If-Match -> 412)."""
        rev_id = new_id("rev")
        now = utc_now_iso()
        with self._lock, self.db.writer_transaction(critical=True) as conn:
            row = conn.execute(
                "SELECT review_version FROM evidence WHERE evidence_id = ?;",
                (evidence_id,),
            ).fetchone()
            if row is None:
                raise KeyError(f"Evidence not found: {evidence_id}")
            current = int(row["review_version"])
            if current != expected_review_version:
                raise ReviewVersionConflictError(
                    f"Evidence {evidence_id} review_version conflict: expected={expected_review_version}, current={current}"
                )
            new_version = current + 1
            conn.execute(
                "UPDATE evidence SET review_status = ?, review_version = ? WHERE evidence_id = ?;",
                (review_status, new_version, evidence_id),
            )
            conn.execute(
                """
                INSERT INTO reviews (
                    review_id, evidence_id, review_version, operator_id, review_status, comment, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?);
                """,
                (rev_id, evidence_id, new_version, operator_id, review_status, comment, now),
            )
        return rev_id, new_version

    def advance_job(self, job_id: str, run_epoch: int, stage: str) -> None:
        """只有持有当前代次的执行者才能领取任务或进入下一阶段。"""
        expected, previous = {
            "EXTRACT": ("QUEUED", "INVENTORY"),
            "MATCH": ("RUNNING", "EXTRACT"),
            "FINALIZE": ("RUNNING", "MATCH"),
        }[stage]
        now = utc_now_iso()
        with self._lock, self.db.writer_transaction() as conn:
            changed = conn.execute(
                "UPDATE jobs SET status = 'RUNNING', stage = ?, started_at = COALESCE(started_at, ?), updated_at = ? "
                "WHERE job_id = ? AND run_epoch = ? AND status = ? AND stage = ?",
                (stage, now, now, job_id, run_epoch, expected, previous),
            )
            if not changed.rowcount:
                raise EpochMismatchError(f"任务代次或状态已变更 {job_id}")

    def fail_job(self, job_id: str, run_epoch: int, error: Exception) -> None:
        now = utc_now_iso()
        code = type(error).__name__
        with self._lock, self.db.writer_transaction(critical=True) as conn:
            changed = conn.execute(
                "UPDATE jobs SET status = 'FAILED', error_code = ?, error_message = ?, finished_at = ?, updated_at = ? "
                "WHERE job_id = ? AND run_epoch = ? AND status = 'RUNNING'",
                (code, "核查执行失败，请检查输入文件和任务配置。", now, now, job_id, run_epoch),
            )
            if changed.rowcount:
                conn.execute(
                    "INSERT INTO job_events (job_id, event_seq, run_epoch, stage, event_type, payload_json, created_at) "
                    "SELECT job_id, (SELECT COALESCE(MAX(event_seq), 0) + 1 FROM job_events WHERE job_id = ?), "
                    "run_epoch, stage, 'JOB_FAILED', ?, ? FROM jobs WHERE job_id = ?",
                    (job_id, canonical_json({"error_code": code}), now, job_id),
                )

    def recover_jobs(self) -> list[str]:
        """单服务进程启动时收回中断的租约，保留用户可手动恢复的暂停状态。"""
        with self._lock, self.db.writer_transaction(critical=True) as conn:
            conn.execute(
                "UPDATE jobs SET status = 'PAUSED', error_code = 'SERVICE_INTERRUPTED', updated_at = ? "
                "WHERE status = 'RUNNING'",
                (utc_now_iso(),),
            )
            conn.execute("UPDATE jobs SET stage = 'INVENTORY' WHERE status = 'QUEUED' AND stage != 'INVENTORY'")
            return [str(row[0]) for row in conn.execute(
                "SELECT job_id FROM jobs WHERE status = 'QUEUED' ORDER BY created_at"
            )]

    def pause_job(self, job_id: str, *, run_epoch: int, reason: str = "PAUSED_BY_SCHEDULER") -> int:
        now = utc_now_iso()
        with self._lock, self.db.writer_transaction(critical=False) as conn:
            row = conn.execute("SELECT run_epoch, status FROM jobs WHERE job_id = ?;", (job_id,)).fetchone()
            if row is None:
                raise KeyError(f"Job not found: {job_id}")
            epoch = int(row["run_epoch"])
            if epoch != run_epoch or row["status"] != "RUNNING":
                raise EpochMismatchError(f"Cannot pause stale job {job_id}")
            conn.execute(
                "UPDATE jobs SET status = 'PAUSED', error_message = ?, updated_at = ? WHERE job_id = ?;",
                (reason, now, job_id),
            )
            seq_row = conn.execute(
                "SELECT COALESCE(MAX(event_seq), 0) AS max_seq FROM job_events WHERE job_id = ?;",
                (job_id,),
            ).fetchone()
            next_seq = int(seq_row["max_seq"]) + 1
            conn.execute(
                """
                INSERT INTO job_events (job_id, event_seq, run_epoch, stage, event_type, payload_json, created_at)
                VALUES (?, ?, ?, 'EXTRACT', 'JOB_PAUSED', ?, ?);
                """,
                (job_id, next_seq, epoch, canonical_json({"reason": reason}), now),
            )
            return epoch

    def resume_job(self, job_id: str) -> int:
        """Increment run_epoch and requeue a PAUSED job (§2.3 & A08)."""
        now = utc_now_iso()
        with self._lock, self.db.writer_transaction(critical=True) as conn:
            row = conn.execute("SELECT run_epoch, status FROM jobs WHERE job_id = ?;", (job_id,)).fetchone()
            if row is None:
                raise KeyError(f"Job not found: {job_id}")
            if row["status"] != "PAUSED":
                raise RuntimeError(f"Cannot resume job {job_id} in status {row['status']}")
            new_epoch = int(row["run_epoch"]) + 1
            conn.execute(
                "UPDATE jobs SET status = 'QUEUED', stage = 'INVENTORY', run_epoch = ?, error_code = NULL, error_message = NULL, updated_at = ? WHERE job_id = ?;",
                (new_epoch, now, job_id),
            )
            seq_row = conn.execute(
                "SELECT COALESCE(MAX(event_seq), 0) AS max_seq FROM job_events WHERE job_id = ?;",
                (job_id,),
            ).fetchone()
            next_seq = int(seq_row["max_seq"]) + 1
            conn.execute(
                """
                INSERT INTO job_events (job_id, event_seq, run_epoch, stage, event_type, payload_json, created_at)
                VALUES (?, ?, ?, 'INVENTORY', 'JOB_RESUMED', ?, ?);
                """,
                (job_id, next_seq, new_epoch, canonical_json({"run_epoch": new_epoch}), now),
            )
            return new_epoch

    def cancel_job(self, job_id: str) -> int:
        """Invalidate old run_epoch in a single transaction and transition to CANCELED (§2.3)."""
        now = utc_now_iso()
        with self._lock, self.db.writer_transaction(critical=True) as conn:
            row = conn.execute("SELECT run_epoch, status FROM jobs WHERE job_id = ?;", (job_id,)).fetchone()
            if row is None:
                raise KeyError(f"Job not found: {job_id}")
            if row["status"] in ("SUCCEEDED", "FAILED", "CANCELED"):
                raise RuntimeError(f"Cannot cancel terminal job {job_id} in status {row['status']}")
            new_epoch = int(row["run_epoch"]) + 1
            conn.execute(
                "UPDATE jobs SET status = 'CANCELED', run_epoch = ?, finished_at = ?, updated_at = ? WHERE job_id = ?;",
                (new_epoch, now, now, job_id),
            )
            seq_row = conn.execute(
                "SELECT COALESCE(MAX(event_seq), 0) AS max_seq FROM job_events WHERE job_id = ?;",
                (job_id,),
            ).fetchone()
            next_seq = int(seq_row["max_seq"]) + 1
            conn.execute(
                """
                INSERT INTO job_events (job_id, event_seq, run_epoch, stage, event_type, payload_json, created_at)
                VALUES (?, ?, ?, 'FINALIZE', 'JOB_CANCELED', ?, ?);
                """,
                (job_id, next_seq, new_epoch, canonical_json({"invalidated_epoch": new_epoch - 1}), now),
            )
            return new_epoch

    def append_job_event(
        self,
        *,
        job_id: str,
        run_epoch: int,
        stage: str,
        event_type: str,
        payload: dict[str, Any],
    ) -> int:
        now = utc_now_iso()
        with self._lock, self.db.writer_transaction(critical=False) as conn:
            seq_row = conn.execute(
                "SELECT COALESCE(MAX(event_seq), 0) AS max_seq FROM job_events WHERE job_id = ?;",
                (job_id,),
            ).fetchone()
            next_seq = int(seq_row["max_seq"]) + 1
            conn.execute(
                """
                INSERT INTO job_events (job_id, event_seq, run_epoch, stage, event_type, payload_json, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?);
                """,
                (job_id, next_seq, run_epoch, stage, event_type, canonical_json(payload), now),
            )
            return next_seq

    def get_committed_work_scopes(self, job_id: str, stage: str) -> set[str]:
        with self.db.read_connection() as conn:
            rows = conn.execute(
                "SELECT scope_key FROM work_items WHERE job_id = ? AND stage = ? AND status = 'COMMITTED';",
                (job_id, stage),
            ).fetchall()
            return {str(r["scope_key"]) for r in rows}

    def lookup_extraction(self, *, domain_id: str, native_key: str) -> dict[str, Any] | None:
        with self.db.read_connection() as conn:
            row = conn.execute(
                "SELECT * FROM extractions WHERE domain_id = ? AND native_key = ?;",
                (domain_id, native_key),
            ).fetchone()
            return dict(row) if row is not None else None

