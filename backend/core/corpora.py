"""Isolated historical corpora, frozen versions, and live revocation enforcement (§1.3, §6.1, §7.1, A09)."""

from __future__ import annotations

import json
from typing import Any

from backend.storage.artifacts import ArtifactStore
from backend.storage.db import DatabaseManager, utc_now_iso
from backend.storage.writer import SingleWriter, canonical_json, new_id, sha256_canonical

CORPUS_ALL_CAPS = ["read", "write", "admin"]


class CorpusAuthError(PermissionError):
    """Raised when corpus access or version authorization is missing or revoked (§7.1)."""


def create_corpus(
    db: DatabaseManager,
    writer: SingleWriter,
    *,
    name: str,
    description: str = "",
    retention_days: int = 365,
    operator_id: str,
) -> dict[str, Any]:
    """Create a historical corpus inside its own isolated authorization domain (§5.1 & §5.2)."""
    dom_id = writer.create_domain(f"corpus_dom_{name}", retention_days=retention_days)
    cid = new_id("crp")
    now = utc_now_iso()
    with writer._lock, db.writer_transaction(critical=True) as conn:
        conn.execute(
            """
            INSERT INTO corpora (corpus_id, domain_id, name, description, retention_days, status, created_at, updated_at)
            VALUES (?, ?, ?, ?, ?, 'ACTIVE', ?, ?);
            """,
            (cid, dom_id, name, description, retention_days, now, now),
        )
        conn.execute(
            """
            INSERT INTO corpus_members (
                corpus_member_id, corpus_id, user_id, capabilities_json, expires_at, revoked_at, created_at, updated_at
            ) VALUES (?, ?, ?, ?, NULL, NULL, ?, ?);
            """,
            (new_id("cmem"), cid, operator_id, canonical_json(CORPUS_ALL_CAPS), now, now),
        )
    return {
        "corpus_id": cid,
        "domain_id": dom_id,
        "name": name,
        "description": description,
        "retention_days": retention_days,
        "status": "ACTIVE",
        "created_at": now,
    }


def grant_corpus_member(
    db: DatabaseManager,
    writer: SingleWriter,
    *,
    corpus_id: str,
    user_id: str,
    capabilities: list[str],
    expires_at: str | None = None,
) -> None:
    now = utc_now_iso()
    with writer._lock, db.writer_transaction(critical=True) as conn:
        conn.execute(
            """
            INSERT INTO corpus_members (
                corpus_member_id, corpus_id, user_id, capabilities_json, expires_at, revoked_at, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, NULL, ?, ?)
            ON CONFLICT(corpus_id, user_id) DO UPDATE SET
                capabilities_json = excluded.capabilities_json,
                expires_at = excluded.expires_at,
                revoked_at = NULL,
                updated_at = excluded.updated_at;
            """,
            (new_id("cmem"), corpus_id, user_id, canonical_json(sorted(set(capabilities))), expires_at, now, now),
        )


def revoke_corpus_member(
    db: DatabaseManager, writer: SingleWriter, *, corpus_id: str, user_id: str
) -> None:
    now = utc_now_iso()
    with writer._lock, db.writer_transaction(critical=True) as conn:
        conn.execute(
            "UPDATE corpus_members SET revoked_at = ?, updated_at = ? WHERE corpus_id = ? AND user_id = ?;",
            (now, now, corpus_id, user_id),
        )


def revoke_corpus_version(
    db: DatabaseManager, writer: SingleWriter, *, corpus_version_id: str
) -> None:
    """Revoke a frozen corpus version, immediately blocking future searches and dependent old results (§7.1)."""
    with writer._lock, db.writer_transaction(critical=True) as conn:
        conn.execute(
            "UPDATE corpus_versions SET status = 'REVOKED' WHERE corpus_version_id = ?;",
            (corpus_version_id,),
        )
        # Also disable any existing server-side exports whose job depended on this corpus version (§7.1)
        conn.execute(
            """
            UPDATE exports SET status = 'DISABLED'
            WHERE result_id IN (
                SELECT r.result_id FROM results r
                JOIN jobs j ON r.job_id = j.job_id
                WHERE j.corpus_version_id = ?
            );
            """,
            (corpus_version_id,),
        )


def require_corpus_cap(db: DatabaseManager, corpus_id: str, user_id: str, required_cap: str) -> dict[str, Any]:
    with db.read_connection() as conn:
        corp = conn.execute(
            "SELECT * FROM corpora WHERE corpus_id = ? AND status = 'ACTIVE';", (corpus_id,)
        ).fetchone()
        if corp is None:
            raise KeyError(f"Corpus not found: {corpus_id}")
        mem = conn.execute(
            "SELECT * FROM corpus_members WHERE corpus_id = ? AND user_id = ?;",
            (corpus_id, user_id),
        ).fetchone()
        if mem is None or mem["revoked_at"] is not None:
            raise CorpusAuthError(f"User {user_id} lacks active access to corpus {corpus_id}")
        if mem["expires_at"] is not None and str(mem["expires_at"]) < utc_now_iso():
            raise CorpusAuthError(f"Corpus membership expired for {user_id}")
        caps = set(json.loads(mem["capabilities_json"] or "[]"))
        if required_cap not in caps and "admin" not in caps:
            raise CorpusAuthError(f"Missing corpus capability {required_cap}")
        return dict(corp)


def verify_corpus_version_access(db: DatabaseManager, corpus_version_id: str, user_id: str) -> dict[str, Any]:
    """Verify both that the corpus version is still FROZEN (not REVOKED) and user still has read access (§7.1)."""
    with db.read_connection() as conn:
        cv = conn.execute(
            "SELECT * FROM corpus_versions WHERE corpus_version_id = ?;", (corpus_version_id,)
        ).fetchone()
        if cv is None:
            raise KeyError(f"Corpus version not found: {corpus_version_id}")
        if cv["status"] != "FROZEN":
            raise CorpusAuthError(f"Corpus version {corpus_version_id} is not active (status={cv['status']})")
    require_corpus_cap(db, str(cv["corpus_id"]), user_id, "read")
    return dict(cv)


def publish_corpus_version(
    db: DatabaseManager,
    store: ArtifactStore,
    writer: SingleWriter,
    *,
    corpus_id: str,
    source_project_id: str,
    project_file_ids: list[str],
    source_license_ref: str,
    operator_id: str,
) -> dict[str, Any]:
    """Publish an immutable frozen corpus version by archiving authorized project files into corpus domain (§6.1)."""
    corp = require_corpus_cap(db, corpus_id, operator_id, "write")
    corpus_domain_id = str(corp["domain_id"])

    with db.read_connection() as conn:
        src_files: list[dict[str, Any]] = []
        for fid in project_file_ids:
            row = conn.execute(
                """
                SELECT pf.*, b.storage_relpath, b.detected_format, b.mime_type
                FROM project_files pf
                JOIN blobs b ON pf.blob_id = b.blob_id
                WHERE pf.project_file_id = ? AND pf.project_id = ? AND pf.status = 'ACTIVE';
                """,
                (fid, source_project_id),
            ).fetchone()
            if row is None:
                raise ValueError(f"Source file {fid} not found in project {source_project_id}")
            src_files.append(dict(row))

    # Copy immutable bytes into the corpus's own isolated domain (§5.1)
    archived_entries: list[dict[str, Any]] = []
    for sf in src_files:
        raw = store.read_relpath(str(sf["storage_relpath"]))
        rel, sha, size = store.store_blob(corpus_domain_id, raw)
        c_blob_id = writer.upsert_blob(
            domain_id=corpus_domain_id,
            sha256=sha,
            byte_length=size,
            detected_format=str(sf["detected_format"]),
            storage_relpath=rel,
            mime_type=str(sf["mime_type"]),
        )
        archived_entries.append(
            {
                "blob_id": c_blob_id,
                "sha256": sha,
                "source_project_id": source_project_id,
                "source_file_id": sf["project_file_id"],
                "display_name": sf["display_name"],
                "original_relpath": sf["original_relpath"],
            }
        )

    cv_id = new_id("cv")
    now = utc_now_iso()
    manifest_digest = sha256_canonical(archived_entries)
    with writer._lock, db.writer_transaction(critical=True) as conn:
        mv = conn.execute(
            "SELECT COALESCE(MAX(version_number), 0) AS mv FROM corpus_versions WHERE corpus_id = ?;",
            (corpus_id,),
        ).fetchone()
        ver_num = int(mv["mv"]) + 1
        conn.execute(
            """
            INSERT INTO corpus_versions (
                corpus_version_id, corpus_id, version_number, status, manifest_digest,
                created_by, published_at, created_at
            ) VALUES (?, ?, ?, 'FROZEN', ?, ?, ?, ?);
            """,
            (cv_id, corpus_id, ver_num, manifest_digest, operator_id, now, now),
        )
        for ent in archived_entries:
            conn.execute(
                """
                INSERT INTO corpus_entries (
                    corpus_entry_id, corpus_version_id, blob_id, source_project_id,
                    source_file_id, source_license_ref, display_name, original_relpath, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?);
                """,
                (
                    new_id("ce"),
                    cv_id,
                    ent["blob_id"],
                    ent["source_project_id"],
                    ent["source_file_id"],
                    source_license_ref,
                    ent["display_name"],
                    ent["original_relpath"],
                    now,
                ),
            )

    return {
        "corpus_version_id": cv_id,
        "corpus_id": corpus_id,
        "version_number": ver_num,
        "status": "FROZEN",
        "entry_count": len(archived_entries),
        "manifest_digest": manifest_digest,
        "published_at": now,
    }


def list_corpus_versions(db: DatabaseManager, corpus_id: str, user_id: str) -> list[dict[str, Any]]:
    require_corpus_cap(db, corpus_id, user_id, "read")
    with db.read_connection() as conn:
        rows = conn.execute(
            "SELECT * FROM corpus_versions WHERE corpus_id = ? ORDER BY version_number DESC;",
            (corpus_id,),
        ).fetchall()
        return [dict(r) for r in rows]


def load_corpus_version_entries(db: DatabaseManager, corpus_version_id: str) -> list[dict[str, Any]]:
    with db.read_connection() as conn:
        rows = conn.execute(
            """
            SELECT ce.*, b.storage_relpath, b.detected_format, b.sha256
            FROM corpus_entries ce
            JOIN blobs b ON ce.blob_id = b.blob_id
            WHERE ce.corpus_version_id = ?
            ORDER BY ce.corpus_entry_id;
            """,
            (corpus_version_id,),
        ).fetchall()
        return [dict(r) for r in rows]
