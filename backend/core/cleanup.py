"""Project cleanup impact planning, reference-safe deletion, and 4-category audit receipts (§6.1 & §7.2)."""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path
from typing import Any

from backend.storage.artifacts import ArtifactStore
from backend.storage.db import DatabaseManager, utc_now_iso
from backend.storage.writer import SingleWriter, canonical_json, new_id


def _impact(conn: sqlite3.Connection, project_id: str) -> dict[str, Any]:
    project = conn.execute(
        "SELECT domain_id FROM projects WHERE project_id = ? AND status = 'ACTIVE'", (project_id,)
    ).fetchone()
    if project is None:
        raise ValueError("项目已进入清理流程")
    rows = conn.execute(
        """
        SELECT pf.blob_id,
               EXISTS(SELECT 1 FROM project_files other WHERE other.blob_id = pf.blob_id
                      AND other.project_id != pf.project_id AND other.status = 'ACTIVE')
               OR EXISTS(SELECT 1 FROM corpus_entries ce WHERE ce.blob_id = pf.blob_id) AS retained
        FROM project_files pf WHERE project_id = ? AND status = 'ACTIVE'
        """,
        (project_id,),
    ).fetchall()
    counts = conn.execute(
        """
        SELECT (SELECT COUNT(*) FROM exports WHERE project_id = ? AND status != 'EXPIRED'),
               (SELECT COUNT(*) FROM jobs WHERE project_id = ?),
               (SELECT COUNT(*) FROM upload_sessions WHERE project_id = ? AND status = 'OPEN')
        """,
        (project_id,) * 3,
    ).fetchone()
    return {
        "project_id": project_id,
        "domain_id": project["domain_id"],
        "active_file_count": len(rows),
        "deletable_blob_ids": sorted({r["blob_id"] for r in rows if not r["retained"]}),
        "retained_by_ref_blob_ids": sorted({r["blob_id"] for r in rows if r["retained"]}),
        "export_count": counts[0],
        "job_count": counts[1],
        "open_upload_count": counts[2],
    }


def create_cleanup_plan(
    db: DatabaseManager, writer: SingleWriter, *, project_id: str, operator_id: str
) -> dict[str, Any]:
    cid = new_id("cln")
    now = utc_now_iso()
    with writer._lock, db.writer_transaction(critical=True) as conn:
        plan_body = _impact(conn, project_id)
        mv = conn.execute(
            "SELECT COALESCE(MAX(plan_version), 0) AS mv FROM cleanups WHERE project_id = ?;",
            (project_id,),
        ).fetchone()
        plan_version = int(mv["mv"]) + 1
        conn.execute(
            """
            INSERT INTO cleanups (
                cleanup_id, project_id, plan_version, status, plan_json, receipt_json, operator_id, created_at
            ) VALUES (?, ?, ?, 'PLANNED', ?, '{}', ?, ?);
            """,
            (cid, project_id, plan_version, canonical_json(plan_body), operator_id, now),
        )

    return {
        "cleanup_id": cid,
        "project_id": project_id,
        "plan_version": plan_version,
        "status": "PLANNED",
        "impact": plan_body,
    }


def execute_cleanup_plan(
    db: DatabaseManager,
    store: ArtifactStore,
    writer: SingleWriter,
    *,
    project_id: str,
    plan_version: int,
    operator_id: str,
) -> dict[str, Any]:
    """Freeze permissions, revoke project references, delete unreferenced files, and persist 4-category receipt (§7.2)."""
    now = utc_now_iso()
    with writer._lock, db.writer_transaction(critical=True) as conn:
        cln = conn.execute(
            "SELECT * FROM cleanups WHERE project_id = ? AND plan_version = ? AND status = 'PLANNED';",
            (project_id, plan_version),
        ).fetchone()
        if cln is None:
            raise ValueError(f"No PLANNED cleanup found for project {project_id} plan_version={plan_version}")
        cleanup_id = str(cln["cleanup_id"])
        plan = json.loads(cln["plan_json"])

        latest = conn.execute(
            "SELECT MAX(plan_version) FROM cleanups WHERE project_id = ?", (project_id,)
        ).fetchone()[0]
        if latest != plan_version or plan != _impact(conn, project_id):
            raise ValueError("清理范围已变更，请重新生成计划")
        conn.execute("UPDATE cleanups SET status = 'RUNNING' WHERE cleanup_id = ?", (cleanup_id,))

        # 1. Freeze project & revoke member access immediately (§7.2)
        conn.execute(
            "UPDATE projects SET status = 'CLEANUP_PENDING', updated_at = ? WHERE project_id = ?;",
            (now, project_id),
        )
        conn.execute(
            "UPDATE members SET revoked_at = COALESCE(revoked_at, ?), updated_at = ? WHERE project_id = ?;",
            (now, now, project_id),
        )
        # Cancel any non-terminal jobs
        conn.execute(
            "UPDATE jobs SET status = 'CANCELED', run_epoch = run_epoch + 1, finished_at = ?, updated_at = ? "
            "WHERE project_id = ? AND status IN ('QUEUED', 'RUNNING', 'PAUSED');",
            (now, now, project_id),
        )
        conn.execute(
            "UPDATE project_files SET status = 'DELETED', updated_at = ? WHERE project_id = ?;",
            (now, project_id),
        )
        conn.execute(
            "UPDATE upload_sessions SET status = 'ABORTED', updated_at = ? "
            "WHERE project_id = ? AND status = 'OPEN'", (now, project_id)
        )
        conn.execute("UPDATE exports SET status = 'DISABLED' WHERE project_id = ?", (project_id,))
        conn.execute(
            "UPDATE evidence SET old_text = NULL, new_text = NULL, source_info_json = '{}', explanation = '' "
            "WHERE pair_id IN (SELECT p.pair_id FROM pairs p JOIN results r USING(result_id) WHERE r.project_id = ?)",
            (project_id,),
        )
        conn.execute(
            "UPDATE results SET status = 'DELETED', summary_json = '{}' WHERE project_id = ?", (project_id,)
        )

        retained_by_ref = plan["retained_by_ref_blob_ids"]
        domain = plan["domain_id"]
        shared = bool(retained_by_ref) or conn.execute(
            "SELECT 1 FROM projects WHERE domain_id = ? AND project_id != ? AND status != 'DELETED' "
            "UNION ALL SELECT 1 FROM corpora WHERE domain_id = ? AND status != 'DELETED'",
            (domain, project_id, domain),
        ).fetchone() is not None
        paths = {
            row[0] for row in conn.execute(
                "SELECT file_relpath FROM exports WHERE project_id = ? AND file_relpath IS NOT NULL "
                "UNION SELECT c.staging_relpath FROM upload_chunks c JOIN upload_sessions s USING(upload_id) "
                "WHERE s.project_id = ?", (project_id, project_id)
            )
        }
        folders = {
            Path("jobs") / row[0]
            for row in conn.execute("SELECT job_id FROM jobs WHERE project_id = ?", (project_id,))
        }
        folders.update(
            Path("staging") / row[0]
            for row in conn.execute("SELECT upload_id FROM upload_sessions WHERE project_id = ?", (project_id,))
        )
        base = Path("domains") / domain
        for bid in plan["deletable_blob_ids"]:
            blob = conn.execute(
                "SELECT storage_relpath FROM blobs WHERE blob_id = ? AND domain_id = ?", (bid, domain)
            ).fetchone()
            if blob:
                paths.add(blob[0])
        if not shared:
            # 域独占时一并处理历史预览、叠图、索引和未登记的临时工件。
            folders.update(base / name for name in ("artifacts", "previews", "indexes", "reports"))
            conn.execute(
                "UPDATE extractions SET inline_text = NULL, geometry_json = '{}', region_inventory_json = '[]', "
                "text_artifact_relpath = NULL, status = 'FAILED', gap_reason = 'PROJECT_DELETED' WHERE domain_id = ?",
                (domain,),
            )
            conn.execute("UPDATE ocr_results SET lines_json = '[]' WHERE domain_id = ?", (domain,))
            conn.execute("UPDATE features SET payload_blob = NULL WHERE domain_id = ?", (domain,))
        else:
            # 同域时只移除本项目的叠图和无引用原件的预览，公共索引仍由域持有。
            artifacts = store.data_root / base / "artifacts"
            prefixes = [f"prev_{bid}_p" for bid in plan["deletable_blob_ids"]]
            prefixes.extend(
                f"vis_{row[0]}_p" for row in conn.execute(
                    "SELECT pair_id FROM pairs JOIN results USING(result_id) WHERE project_id = ?",
                    (project_id,),
                )
            )
            if artifacts.is_dir():
                folders.update(
                    base / "artifacts" / child.name for child in artifacts.iterdir()
                    if child.name.startswith(tuple(prefixes))
                )

    cleaned_files = 0
    failed_retry: list[str] = []
    root = store.data_root.resolve()
    for folder in folders:
        try:
            directory = root / folder
            if directory.resolve() != directory or not directory.is_relative_to(root):
                raise OSError("目录不属于清理范围")
            if directory.is_dir():
                paths.update(p.relative_to(root).as_posix() for p in directory.rglob("*") if p.is_file())
        except OSError:
            failed_retry.append(folder.as_posix())
    for rel in sorted(paths):
        try:
            if store.remove_file(rel):
                cleaned_files += 1
        except OSError:
            failed_retry.append(rel)

    final_status = "PARTIAL_FAILED" if failed_retry else "COMPLETED"
    receipt = {
        "cleaned": {"count": cleaned_files},
        "retained_by_ref": {"count": len(retained_by_ref), "reason": "ACTIVE_PROJECT_OR_CORPUS_REFERENCE"},
        "pending_expiry": {"count": 0, "reason": "WAL_AND_AUDIT_RETENTION_BOUNDARY"},
        "failed_retry": {"count": len(failed_retry), "items_count": len(failed_retry)},
    }
    done_ts = utc_now_iso()
    with writer._lock, db.writer_transaction(critical=True) as conn:
        conn.execute(
            "UPDATE cleanups SET status = ?, receipt_json = ?, completed_at = ? WHERE cleanup_id = ?;",
            (final_status, canonical_json(receipt), done_ts, cleanup_id),
        )
        conn.execute(
            "UPDATE projects SET status = 'DELETED', updated_at = ? WHERE project_id = ?;",
            (done_ts, project_id),
        )
        # Minimal audit log without raw document text or sensitive paths (§7.2)
        conn.execute(
            """
            INSERT INTO audit_logs (
                audit_id, domain_id, project_id, job_id, event_type, operator_id, error_code, outcome, created_at
            ) VALUES (?, ?, ?, NULL, 'PROJECT_CLEANUP', ?, NULL, ?, ?);
            """,
            (new_id("aud"), plan.get("domain_id"), project_id, operator_id, final_status, done_ts),
        )

    return {
        "cleanup_id": cleanup_id,
        "project_id": project_id,
        "plan_version": plan_version,
        "status": final_status,
        "receipt": receipt,
        "completed_at": done_ts,
    }
