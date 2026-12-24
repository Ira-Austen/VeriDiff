"""M0 verification: SQLite WAL schema, tiered durability, epoch fencing, OpenAPI, and YAML profiles."""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest
import yaml
from fastapi.testclient import TestClient
from openapi_spec_validator import validate as validate_openapi

from backend.core.profiles import (
    ProfileValidationError,
    load_builtin_profiles,
    parse_profile_yaml,
)
from backend.main import create_app
from backend.storage.artifacts import ArtifactStore
from backend.storage.db import (
    DatabaseManager,
    SQLiteVersionError,
    assert_safe_sqlite_version,
    is_safe_sqlite_version,
)
from backend.storage.writer import (
    EpochMismatchError,
    ReviewVersionConflictError,
    SingleWriter,
    build_native_key,
)

REPO_ROOT = Path(__file__).resolve().parents[1]


def test_sqlite_version_hard_check() -> None:
    actual = assert_safe_sqlite_version()
    assert is_safe_sqlite_version(actual)
    assert is_safe_sqlite_version("3.51.3")
    assert is_safe_sqlite_version("3.53.1")
    assert is_safe_sqlite_version("3.50.7")
    assert is_safe_sqlite_version("3.44.6")
    assert not is_safe_sqlite_version("3.44.5")
    assert not is_safe_sqlite_version("3.50.4")
    assert not is_safe_sqlite_version("3.51.2")
    with pytest.raises(SQLiteVersionError):
        assert_safe_sqlite_version("3.50.4")


def test_sqlite_wal_migration_and_full_roundtrip(tmp_path: Path) -> None:
    db = DatabaseManager(tmp_path / "data" / "app.db")
    applied = db.apply_migrations()
    assert applied == ["0001_init", "0002_result_units"]
    # Second call is idempotent and verifies checksum
    assert db.apply_migrations() == []

    store = ArtifactStore(tmp_path / "data")
    writer = SingleWriter(db)

    dom_id = writer.create_domain("domain-contract-test")
    proj_id = writer.create_project(domain_id=dom_id, name="Contract Diff Pilot")
    writer.grant_member(project_id=proj_id, user_id="u_alice", capabilities=["read", "execute", "review"])

    # Store two separate project files backed by identical bytes -> must keep distinct project_file_id (§5.2)
    rel, sha, size = store.store_blob(dom_id, b"identical-contract-bytes")
    blob_id = writer.upsert_blob(
        domain_id=dom_id, sha256=sha, byte_length=size, detected_format="pdf", storage_relpath=rel
    )
    pf_old = writer.add_project_file(
        project_id=proj_id,
        blob_id=blob_id,
        original_relpath="old/contract.pdf",
        display_name="contract.pdf",
        role="reference",
        folder_group="old",
    )
    pf_new = writer.add_project_file(
        project_id=proj_id,
        blob_id=blob_id,
        original_relpath="new/contract.pdf",
        display_name="contract.pdf",
        role="target",
        folder_group="new",
    )
    assert pf_old != pf_new

    unit_id = writer.upsert_unit(
        blob_id=blob_id,
        enumerator_version="pdf_v1",
        unit_kind="physical_page",
        unit_index=1,
        unit_locator="page:1",
    )
    ext_id = writer.save_extraction(
        domain_id=dom_id,
        unit_id=unit_id,
        native_key=build_native_key(
            domain_id=dom_id,
            blob_id=blob_id,
            unit_locator="page:1",
            adapter_digest="adp1",
            view="default",
            render_policy_digest="rp1",
        ),
        adapter_digest="adp1",
        view="default",
        render_policy_digest="rp1",
        source_kind="hybrid_ocr",
        inline_text="应付金额为120,000.00元",
        status="CHECKED",
    )

    job_id, input_ids = writer.create_job(
        project_id=proj_id,
        compare_mode="pair_diff",
        profile_id="contract_diff",
        profile_version=1,
        quality_tier="strict_audit",
        frozen_config={"compare_mode": "pair_diff"},
        required_channels=["text", "critical_fields", "visual"],
        inputs=[
            {
                "source_kind": "project_file",
                "project_file_id": pf_old,
                "blob_id": blob_id,
                "role": "reference",
                "display_name": "contract.pdf",
                "original_relpath": "old/contract.pdf",
            },
            {
                "source_kind": "project_file",
                "project_file_id": pf_new,
                "blob_id": blob_id,
                "role": "target",
                "display_name": "contract.pdf",
                "original_relpath": "new/contract.pdf",
            },
        ],
        created_by="u_alice",
    )

    writer.advance_job(job_id, 1, "EXTRACT")
    # Epoch fencing & idempotent work item commit (§5.4)
    seq1 = writer.commit_work_item(
        job_id=job_id,
        run_epoch=1,
        stage="EXTRACT",
        scope_key=f"{input_ids[0]}:page:1:text",
        config_digest="cfg1",
        pipeline_digest="pipe1",
        elapsed_ms=12.5,
    )
    assert seq1 == 1

    # Stale epoch must be rejected
    with pytest.raises(EpochMismatchError):
        writer.commit_work_item(
            job_id=job_id,
            run_epoch=99,
            stage="EXTRACT",
            scope_key=f"{input_ids[0]}:page:1:text",
            config_digest="cfg1",
            pipeline_digest="pipe1",
        )

    # Freeze FINAL result under synchronous=FULL with PARTIAL coverage + CHANGES_FOUND (§1.2)
    writer.advance_job(job_id, 1, "MATCH")
    writer.advance_job(job_id, 1, "FINALIZE")
    result_id = writer.freeze_result(
        job_id=job_id,
        project_id=proj_id,
        run_epoch=1,
        coverage="PARTIAL",
        outcome="CHANGES_FOUND",
        selected_units=2,
        fully_checked_units=1,
        gaps=[{"input_id": input_ids[1], "page": 1, "channel": "visual", "reason": "REGISTRATION_UNCERTAIN"}],
        summary={"unpaired_old": [], "unpaired_new": [], "pending_pairings": [], "metadata_clues": []},
        pairs=[
            {
                "input_a_id": input_ids[0],
                "input_b_id": input_ids[1],
                "coverage": "PARTIAL",
                "outcome": "CHANGES_FOUND",
                "selected_units": 2,
                "fully_checked_units": 1,
                "evidence": [
                    {
                        "evidence_id": "ev_amount_1",
                        "event_id": "chg_01",
                        "channel": "critical_fields",
                        "evidence_type": "DIFF_MOD",
                        "field_name": "amount",
                        "old_text": "120,000.00",
                        "new_text": "130,000.00",
                        "anchors": [
                            {
                                "side": "A",
                                "input_id": input_ids[0],
                                "extraction_id": ext_id,
                                "unit_index": 1,
                                "char_start": 5,
                                "char_end": 15,
                                "utf16_start": 5,
                                "utf16_end": 15,
                                "granularity": "line",
                                "polygon": [[10, 20], [100, 20], [100, 40], [10, 40]],
                            }
                        ],
                    }
                ],
            }
        ],
    )
    assert result_id.startswith("res_")

    # Optimistic-locking review append (If-Match -> 412 on stale version)
    _, new_ver = writer.append_review(
        evidence_id="ev_amount_1",
        expected_review_version=1,
        operator_id="u_alice",
        review_status="CONFIRMED",
        comment="Verified amount increase",
    )
    assert new_ver == 2
    with pytest.raises(ReviewVersionConflictError):
        writer.append_review(
            evidence_id="ev_amount_1",
            expected_review_version=1,
            operator_id="u_bob",
            review_status="IGNORED",
        )

    # Read-only connection verifies persisted rows and enforces query_only
    with db.read_connection() as conn:
        row = conn.execute("SELECT availability, coverage, outcome FROM results WHERE result_id = ?;", (result_id,)).fetchone()
        assert dict(row) == {"availability": "FINAL", "coverage": "PARTIAL", "outcome": "CHANGES_FOUND"}
        with pytest.raises(sqlite3.OperationalError):
            conn.execute("DELETE FROM results;")


def test_openapi_contract_is_valid_3_1() -> None:
    spec_path = REPO_ROOT / "contracts" / "openapi.yaml"
    spec = yaml.safe_load(spec_path.read_text(encoding="utf-8"))
    validate_openapi(spec)
    # Verify key §6.1 endpoints exist
    paths = spec["paths"]
    assert "/api/v1/capabilities" in paths
    assert "/api/v1/projects/{pid}/results/{rid}/summary" in paths
    assert "/api/v1/projects/{pid}/results/{rid}/pairs/{pair_id}/visual" in paths
    assert "/api/v1/projects/{pid}/results/{rid}/evidence/{eid}/review" in paths
    assert "/api/v1/cleanups/{cleanup_id}" in paths


def test_builtin_profiles_and_strict_yaml_rejection() -> None:
    profiles = load_builtin_profiles()
    assert set(profiles.keys()) == {
        "general",
        "bidding",
        "academic_report",
        "contract_diff",
        "archive_dedup",
    }
    assert profiles["contract_diff"].quality_tier == "strict_audit"
    assert profiles["general"].quality_tier == "fast_similarity"

    # Duplicate key must be rejected (§1.4)
    dup_yaml = """
schema_version: 1
profile_id: test_dup
profile_id: test_dup_2
compare_mode: all_to_all
required_channels: [text]
"""
    with pytest.raises(ProfileValidationError, match="Duplicate YAML key"):
        parse_profile_yaml(dup_yaml)

    # Unknown key must be rejected (§1.4)
    unknown_yaml = """
schema_version: 1
profile_id: test_unknown
compare_mode: all_to_all
required_channels: [text]
rogue_flag: true
"""
    with pytest.raises(ProfileValidationError):
        parse_profile_yaml(unknown_yaml)

    # pair_diff with template_exclusion=true must be rejected by mode invariant (§1.4)
    bad_diff_yaml = """
schema_version: 1
profile_id: bad_diff
compare_mode: pair_diff
required_channels: [text]
matching:
  template_exclusion: true
  high_frequency_policy: keep
"""
    with pytest.raises(ProfileValidationError, match="forbids template_exclusion"):
        parse_profile_yaml(bad_diff_yaml)

    # Executable YAML tag must be rejected (§1.4)
    exec_tag_yaml = """
schema_version: 1
profile_id: !!python/object/apply:os.system ["echo pwned"]
compare_mode: all_to_all
required_channels: [text]
"""
    with pytest.raises(ProfileValidationError):
        parse_profile_yaml(exec_tag_yaml)


def test_fastapi_capabilities_and_offline_docs_disabled(tmp_path: Path) -> None:
    app = create_app(data_dir=tmp_path / "data", docs_enabled=False)
    client = TestClient(app)
    resp = client.get("/api/v1/capabilities")
    assert resp.status_code == 200
    data = resp.json()
    assert data["api_version"] == "v1"
    assert is_safe_sqlite_version(data["sqlite_version"])
    assert "contract_diff" in data["profiles"]
    # External CDN Swagger docs must be disabled (§7.3)
    assert client.get("/docs").status_code == 404
