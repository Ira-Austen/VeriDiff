"""Tests for advanced folder comparison rules: globs, size/hidden filters, cross-dir moves/renames, and sync manifests."""

from __future__ import annotations

import json
from pathlib import Path

from fastapi.testclient import TestClient

from backend.main import create_app


def _upload_folder(
    client: TestClient, pid: str, relpath: str, data: bytes, folder_group: str
) -> str:
    role = "reference" if folder_group == "old" else "target"
    sess = client.post(
        f"/api/v1/projects/{pid}/uploads",
        json={
            "filename": relpath.split("/")[-1],
            "original_relpath": relpath,
            "role": role,
            "folder_group": folder_group,
            "total_bytes": len(data),
        },
    ).json()
    client.put(f"/api/v1/projects/{pid}/uploads/{sess['upload_id']}/chunks/0", content=data)
    return str(
        client.post(f"/api/v1/projects/{pid}/uploads/{sess['upload_id']}/complete").json()[
            "project_file_id"
        ]
    )


def test_folder_filter_rules_globs_hidden_and_size_exclusion(tmp_path: Path) -> None:
    """Filter rules cleanly exclude temp/hidden/undersized files without leaking them into unpaired on confirm."""
    app = create_app(data_dir=tmp_path / "data")
    with TestClient(app) as client:
        pid = client.post("/api/v1/projects", json={"name": "Folder Rules Filter"}).json()["project_id"]

        # Active pair
        f_old_ok = _upload_folder(client, pid, "old/docs/guide.txt", b"Guide v1 content body\n" * 5, "old")
        f_new_ok = _upload_folder(client, pid, "new/docs/guide.txt", b"Guide v2 content body\n" * 5, "new")
        # Excluded noise files
        _upload_folder(client, pid, "old/.DS_Store", b"finder-meta", "old")
        _upload_folder(client, pid, "old/docs/~$guide.docx", b"lock", "old")
        _upload_folder(client, pid, "new/temp/scratch.tmp", b"temp-scratch-data" * 5, "new")
        _upload_folder(client, pid, "new/tiny.txt", b"hi", "new")

        rules = {
            "exclude_globs": ["*.tmp"],
            "ignore_hidden_files": True,
            "min_bytes": 20,
        }

        prev = client.post(
            f"/api/v1/projects/{pid}/pairings",
            json={"action": "preview", "rules": rules},
        ).json()
        assert len(prev["confirmed"]) == 1
        assert prev["confirmed"][0]["old_file_id"] == f_old_ok
        assert prev["confirmed"][0]["new_file_id"] == f_new_ok
        assert prev["confirmed"][0]["same_content"] is False
        assert len(prev["excluded_old"]) == 2
        assert len(prev["excluded_new"]) == 2
        assert prev["rule_stats"]["excluded_total"] == 4
        assert prev["unpaired_old"] == []
        assert prev["unpaired_new"] == []

        # Confirm with rules -> excluded files MUST NOT leak into unpaired_old / unpaired_new
        conf = client.post(
            f"/api/v1/projects/{pid}/pairings",
            json={"action": "confirm", "confirmed_pairs": [], "rules": rules},
        ).json()
        assert conf["pairing_version"] == 1
        assert len(conf["confirmed"]) == 1
        assert conf["unpaired_old"] == []
        assert conf["unpaired_new"] == []
        assert len(conf["excluded_old"]) == 2
        assert len(conf["excluded_new"]) == 2


def test_cross_dir_moves_case_insensitive_and_similar_renames(tmp_path: Path) -> None:
    """Detect case-insensitive paths, cross-subdir SHA-256 moves, and high-similarity filename renames."""
    app = create_app(data_dir=tmp_path / "data")
    with TestClient(app) as client:
        pid = client.post("/api/v1/projects", json={"name": "Folder Moves & Renames"}).json()["project_id"]

        # 1. Case-only path difference
        f_old_case = _upload_folder(client, pid, "old/Docs/Spec.txt", b"Same spec body", "old")
        f_new_case = _upload_folder(client, pid, "new/docs/spec.txt", b"Same spec body", "new")

        # 2. Cross-subdir exact SHA-256 move + rename
        move_bytes = b"Unique immutable compliance policy document 2026.\n"
        f_old_move = _upload_folder(client, pid, "old/legal/policy.txt", move_bytes, "old")
        f_new_move = _upload_folder(client, pid, "new/archive/2026/policy_archived.txt", move_bytes, "new")

        # 3. Same-dir high-similarity rename with modified content
        f_old_ren = _upload_folder(client, pid, "old/contract_2025_v1.txt", b"Amount 1000", "old")
        f_new_ren = _upload_folder(client, pid, "new/contract_2025_v2.txt", b"Amount 2000", "new")

        # Default strict mode: all 3 are PENDING_CONFIRMATION (never blind-matched)
        strict_prev = client.post(
            f"/api/v1/projects/{pid}/pairings", json={"action": "preview"}
        ).json()
        assert strict_prev["confirmed"] == []
        assert len(strict_prev["pending_pairings"]) == 3
        reasons = {p["reason"] for p in strict_prev["pending_pairings"]}
        assert "CASE_FOLDED_OR_DUPLICATE_PATH_COLLISION" in reasons
        assert "IDENTICAL_CONTENT_SHA256" in reasons
        assert "SIMILAR_FILENAME_RENAME" in reasons

        # With case_insensitive_paths + auto_confirm_exact_moves: #1 & #2 auto-confirm, #3 stays pending rename
        smart_prev = client.post(
            f"/api/v1/projects/{pid}/pairings",
            json={
                "action": "preview",
                "rules": {
                    "case_insensitive_paths": True,
                    "auto_confirm_exact_moves": True,
                    "detect_cross_dir_moves": True,
                    "detect_similar_renames": True,
                },
            },
        ).json()
        confirmed_pairs = {(c["old_file_id"], c["new_file_id"]): c for c in smart_prev["confirmed"]}
        assert (f_old_case, f_new_case) in confirmed_pairs
        assert confirmed_pairs[(f_old_case, f_new_case)]["match_kind"] == "EXACT_PATH_ICASE"
        assert confirmed_pairs[(f_old_case, f_new_case)]["same_content"] is True

        assert (f_old_move, f_new_move) in confirmed_pairs
        assert confirmed_pairs[(f_old_move, f_new_move)]["match_kind"] == "MOVED_EXACT_CONTENT"
        assert confirmed_pairs[(f_old_move, f_new_move)]["move_kind"] == "MOVED_AND_RENAMED"

        assert len(smart_prev["pending_pairings"]) == 1
        ren = smart_prev["pending_pairings"][0]
        assert ren["old_file_id"] == f_old_ren and ren["new_file_id"] == f_new_ren
        assert ren["reason"] == "SIMILAR_FILENAME_RENAME"
        assert ren["similarity"] >= 0.72


def test_folder_sync_manifest_json_csv_and_markdown(tmp_path: Path) -> None:
    """Export deterministic sync manifests in JSON, formula-safe CSV, and Markdown formats."""
    app = create_app(data_dir=tmp_path / "data")
    with TestClient(app) as client:
        pid = client.post("/api/v1/projects", json={"name": "Folder Sync Manifest"}).json()["project_id"]

        _upload_folder(client, pid, "old/same.txt", b"identical bytes", "old")
        _upload_folder(client, pid, "new/same.txt", b"identical bytes", "new")
        _upload_folder(client, pid, "old/changed.txt", b"old body", "old")
        _upload_folder(client, pid, "new/changed.txt", b"new body updated", "new")
        _upload_folder(client, pid, "old/only_old.txt", b"legacy", "old")
        _upload_folder(client, pid, "new/=formula_name.txt", b"brand new", "new")
        _upload_folder(client, pid, "new/skip.tmp", b"ignored", "new")

        rules = {"exclude_globs": ["*.tmp"]}

        # 1. JSON mirror_old_to_new
        r_json = client.post(
            f"/api/v1/projects/{pid}/pairings/sync-manifest",
            json={"direction": "mirror_old_to_new", "format": "json", "rules": rules},
        )
        assert r_json.status_code == 200
        manifest = json.loads(r_json.content.decode("utf-8"))
        actions = {a["action"] for a in manifest["actions"]}
        assert {
            "SKIP_IDENTICAL",
            "UPDATE_NEW_FROM_OLD",
            "COPY_OLD_TO_NEW",
            "DELETE_NEW_EXTRA",
            "SKIP_EXCLUDED",
        }.issubset(actions)

        # 2. CSV mirror_new_to_old (checks direction flip + formula-safe sanitization)
        r_csv = client.post(
            f"/api/v1/projects/{pid}/pairings/sync-manifest",
            json={"direction": "mirror_new_to_old", "format": "csv", "rules": rules},
        )
        assert r_csv.status_code == 200
        csv_text = r_csv.content.decode("utf-8-sig")
        assert "UPDATE_OLD_FROM_NEW" in csv_text
        assert "COPY_NEW_TO_OLD" in csv_text
        assert "DELETE_OLD_EXTRA" in csv_text

        # 3. Markdown audit_diff_only
        r_md = client.post(
            f"/api/v1/projects/{pid}/pairings/sync-manifest",
            json={"direction": "audit_diff_only", "format": "markdown", "rules": rules},
        )
        assert r_md.status_code == 200
        md_text = r_md.content.decode("utf-8")
        assert "# VeriDiff 文件夹对比与同步行动清单" in md_text
        assert "AUDIT_MODIFIED" in md_text
        assert "SKIP_EXCLUDED" in md_text
