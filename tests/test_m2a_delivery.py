"""M2a acceptance tests: XLSX/PPTX (A10), folder_pair_diff & cleanup (A09), Word report, and LAN TLS guard."""

from __future__ import annotations

import hashlib
import io
from pathlib import Path

import pytest
from docx import Document
from fastapi.testclient import TestClient
from openpyxl import Workbook
from pptx import Presentation
from pptx.chart.data import CategoryChartData
from pptx.enum.chart import XL_CHART_TYPE
from pptx.util import Inches

from backend.adapters.pptx_adapter import extract_pptx_presentation
from backend.adapters.xlsx_adapter import extract_xlsx_workbook
from backend.core.security import (
    NetworkSecurityConfig,
    NetworkSecurityError,
    validate_network_security,
)
from backend.main import create_app


def _upload_folder_file(
    client: TestClient,
    pid: str,
    relpath: str,
    raw: bytes,
    *,
    role: str,
    folder_group: str | None = None,
) -> str:
    sha = hashlib.sha256(raw).hexdigest()
    filename = Path(relpath).name
    sess = client.post(
        f"/api/v1/projects/{pid}/uploads",
        json={
            "filename": filename,
            "original_relpath": relpath,
            "total_bytes": len(raw),
            "chunk_size": max(len(raw), 1),
            "role": role,
            "folder_group": folder_group,
            "expected_sha256": sha,
        },
    )
    assert sess.status_code == 201
    uid = sess.json()["upload_id"]
    assert client.put(f"/api/v1/projects/{pid}/uploads/{uid}/chunks/0", content=raw).status_code == 200
    done = client.post(f"/api/v1/projects/{pid}/uploads/{uid}/complete")
    assert done.status_code == 201
    return str(done.json()["project_file_id"])


def test_a10_xlsx_formula_missing_cache_and_hidden_sheet(tmp_path: Path) -> None:
    """A10 & §3.1: Formula without cached value MUST report UNKNOWN + FORMULA_CACHE_MISSING (never empty/0)."""
    wb = Workbook()
    ws = wb.active
    ws.title = "Budget"
    ws["A1"] = "Item"
    ws["B1"] = "Amount"
    ws["A2"] = "Software"
    ws["B2"] = 120000
    ws["A3"] = "Total"
    ws["B3"] = "=SUM(B2:B2)"  # openpyxl writes formula with NO cached value!
    ws.merge_cells("C1:D1")
    ws["C1"] = "MergedNote"

    hidden = wb.create_sheet("HiddenAudit")
    hidden.sheet_state = "hidden"
    hidden["A1"] = "SecretDiscount"
    hidden["B1"] = "15%"

    xlsx_path = tmp_path / "budget.xlsx"
    wb.save(xlsx_path)

    res = extract_xlsx_workbook(xlsx_path, include_hidden_sheets=True)
    assert len(res.sheets) == 2
    budget = res.sheets[0]
    assert "C1:D1" in budget.merged_ranges

    b3 = next(c for c in budget.cells if c.coordinate == "B3")
    assert b3.formula_text == "=SUM(B2:B2)"
    assert b3.cached_value == "UNKNOWN"
    assert b3.cache_missing is True
    assert any(g["reason"] == "FORMULA_CACHE_MISSING" and g.get("cell") == "B3" for g in res.gaps)
    assert any("HIDDEN_SHEET_INCLUDED" in g["reason"] for g in res.gaps)
    assert "SecretDiscount" in res.combined_text


def test_a10_pptx_slides_tables_notes_hidden_and_chart_gap(tmp_path: Path) -> None:
    """A10 & §3.1: PPTX extracts slide text, tables, notes, hidden slides, and flags charts as gaps."""
    prs = Presentation()
    s1 = prs.slides.add_slide(prs.slide_layouts[5])
    s1.shapes.title.text = "项目报价方案"
    tbl_shape = s1.shapes.add_table(2, 2, Inches(1), Inches(2), Inches(6), Inches(1.5))
    tbl_shape.table.cell(0, 0).text = "模块"
    tbl_shape.table.cell(0, 1).text = "金额"
    tbl_shape.table.cell(1, 0).text = "离线比对引擎"
    tbl_shape.table.cell(1, 1).text = "120,000.00"
    s1.notes_slide.notes_text_frame.text = "演讲备注：确认离线交付周期"

    # Add a chart object that must be surfaced as an unparsed gap (§3.1)
    chart_data = CategoryChartData()
    chart_data.categories = ["Q1", "Q2"]
    chart_data.add_series("Cost", (10, 20))
    s1.shapes.add_chart(XL_CHART_TYPE.COLUMN_CLUSTERED, Inches(1), Inches(4), Inches(4), Inches(2), chart_data)

    # Hidden slide (<p:sld show="0">)
    s2 = prs.slides.add_slide(prs.slide_layouts[5])
    s2.shapes.title.text = "隐藏备忘页"
    s2._element.set("show", "0")

    pptx_path = tmp_path / "proposal.pptx"
    prs.save(pptx_path)

    res = extract_pptx_presentation(pptx_path, include_hidden_slides=True, include_notes=True)
    assert len(res.slides) == 2
    assert res.slides[0].is_hidden is False
    assert res.slides[1].is_hidden is True
    assert "项目报价方案" in res.combined_text
    assert "离线比对引擎\t120,000.00" in res.combined_text
    assert "演讲备注：确认离线交付周期" in res.combined_text
    assert "隐藏备忘页" in res.combined_text
    assert any(g["reason"] == "UNPARSED_CHART_OBJECT_NEEDS_REVIEW" for g in res.gaps)
    assert any(g["reason"] == "HIDDEN_SLIDE_INCLUDED" for g in res.gaps)


def test_a09_folder_pair_diff_summary_word_export_and_cleanup_receipt(tmp_path: Path) -> None:
    """A09 & §6.1/§6.3/§7.2: folder_pair_diff, unpaired summary, archival Word export, and reference-safe cleanup."""
    app = create_app(data_dir=tmp_path / "data")
    client = TestClient(app)

    pid_a = client.post("/api/v1/projects", json={"name": "Folder Diff Project A"}).json()["project_id"]
    pid_b = client.post("/api/v1/projects", json={"name": "Project B Sharing Blob"}).json()["project_id"]

    # Shared bytes also uploaded to Project B -> cleanup of Project A MUST NOT delete shared blob!
    shared_bytes = "第一条 合同金额 120,000.00 元整。\n".encode()
    new_contract_bytes = "第一条 合同金额 130,000.00 元整。\n".encode()
    old_only_bytes = "仅旧目录存在的文件。\n".encode()
    new_only_bytes = "仅新目录存在的文件。\n".encode()
    stem_old_bytes = "附件说明旧版。\n".encode()
    stem_new_bytes = "附件说明新版。\n".encode()

    # Upload shared blob to Project B (different project/domain test or same blob ref)
    _upload_folder_file(client, pid_b, "keep.txt", shared_bytes, role="target")

    # Upload folder tree into Project A:
    # 1. Exact path match: old/contract.txt <-> new/contract.txt
    f_old_exact = _upload_folder_file(client, pid_a, "old/contract.txt", shared_bytes, role="reference", folder_group="old")
    f_new_exact = _upload_folder_file(client, pid_a, "new/contract.txt", new_contract_bytes, role="target", folder_group="new")
    # 2. Extension-changed candidate (MUST be PENDING_CONFIRMATION, never auto-paired!)
    f_old_ext = _upload_folder_file(client, pid_a, "old/annex.txt", stem_old_bytes, role="reference", folder_group="old")
    f_new_ext = _upload_folder_file(client, pid_a, "new/annex.md", stem_new_bytes, role="target", folder_group="new")
    # 3. Unpaired old & unpaired new
    f_old_only = _upload_folder_file(client, pid_a, "old/legacy.txt", old_only_bytes, role="reference", folder_group="old")
    f_new_only = _upload_folder_file(client, pid_a, "new/added.txt", new_only_bytes, role="target", folder_group="new")

    # Step 1: Preview pairings
    prev = client.post(f"/api/v1/projects/{pid_a}/pairings", json={"action": "preview"}).json()
    assert len(prev["confirmed"]) == 1
    assert prev["confirmed"][0]["old_file_id"] == f_old_exact
    assert prev["confirmed"][0]["new_file_id"] == f_new_exact
    assert len(prev["pending_pairings"]) == 1
    assert prev["pending_pairings"][0]["old_file_id"] == f_old_ext
    assert len(prev["unpaired_old"]) == 1 and prev["unpaired_old"][0]["project_file_id"] == f_old_only
    assert len(prev["unpaired_new"]) == 1 and prev["unpaired_new"][0]["project_file_id"] == f_new_only

    # Step 2: Confirm pairing version 1 leaving extension-changed candidate still PENDING
    conf1 = client.post(
        f"/api/v1/projects/{pid_a}/pairings",
        json={"action": "confirm", "confirmed_pairs": []},
    ).json()
    pver = conf1["pairing_version"]
    assert pver == 1

    # Step 3: Run folder_pair_diff -> processes confirmed pair AND surfaces pending/unpaired in GET R/summary!
    job = client.post(
        f"/api/v1/projects/{pid_a}/jobs",
        json={
            "compare_mode": "folder_pair_diff",
            "profile_id": "contract_diff",
            "profile_version": 1,
            "pairing_version": pver,
            "inputs": [
                {"project_file_id": f_old_exact, "role": "reference"},
                {"project_file_id": f_new_exact, "role": "target"},
                {"project_file_id": f_old_ext, "role": "reference"},
                {"project_file_id": f_new_ext, "role": "target"},
                {"project_file_id": f_old_only, "role": "reference"},
                {"project_file_id": f_new_only, "role": "target"},
            ],
            "required_channels": ["text", "critical_fields"],
            "execute_sync": True,
        },
    )
    assert job.status_code == 202
    rid = job.json()["result_id"]

    summary = client.get(f"/api/v1/projects/{pid_a}/results/{rid}/summary").json()
    assert summary["outcome"] == "CHANGES_FOUND"
    assert summary["coverage"] == "PARTIAL"  # Unresolved pending pairing blocks COMPLETE (§1.3)!
    assert len(summary["pending_pairings"]) == 1
    assert len(summary["unpaired_old"]) == 1
    assert len(summary["unpaired_new"]) == 1

    # Step 4: Export archival Word (.docx) evidence report and verify round-trip content (§6.3)
    exp_docx = client.post(
        f"/api/v1/projects/{pid_a}/results/{rid}/exports",
        json={"format": "docx", "reveal_text": True},
    )
    assert exp_docx.status_code == 202
    dl = client.get(exp_docx.json()["download_url"])
    assert dl.status_code == 200
    assert "wordprocessingml" in dl.headers["content-type"]

    parsed_docx = Document(io.BytesIO(dl.content))
    full_docx_text = "\n".join(p.text for p in parsed_docx.paragraphs) + "\n" + "\n".join(
        cell.text for t in parsed_docx.tables for r in t.rows for cell in r.cells
    )
    assert "VeriDiff 离线文档核查证据报告" in full_docx_text
    assert "120,000.00" in full_docx_text
    assert "130,000.00" in full_docx_text
    assert "PENDING_FOLDER_PAIRING" in full_docx_text

    hidden = client.post(
        f"/api/v1/projects/{pid_a}/results/{rid}/exports",
        json={"format": "json", "reveal_metadata": False},
    )
    report = client.get(hidden.json()["download_url"])
    assert "PENDING_FOLDER_PAIRING" in report.text
    assert all(name not in report.text for name in ("contract.txt", "annex.", "legacy.txt", "added.txt"))

    # Step 5: Cleanup lifecycle (cleanup-plan -> DELETE P?plan_version=N -> audit receipt) (§6.1 & §7.2)
    plan = client.post(f"/api/v1/projects/{pid_a}/cleanup-plan").json()
    assert plan["plan_version"] == 1
    assert plan["impact"]["active_file_count"] == 6

    # Stale plan_version must fail with 409
    assert client.delete(f"/api/v1/projects/{pid_a}?plan_version=99").status_code == 409

    # Valid plan_version executes cleanup and returns 4-category receipt
    deleted = client.delete(f"/api/v1/projects/{pid_a}?plan_version=1")
    assert deleted.status_code == 202
    ddata = deleted.json()
    assert ddata["status"] == "COMPLETED"
    assert ddata["receipt"]["cleaned"]["count"] >= 6
    cleanup_id = ddata["cleanup_id"]

    # Unauthorized user CANNOT read cleanup receipt (403); audit operator CAN read receipt (200)
    assert (
        client.get(
            f"/api/v1/cleanups/{cleanup_id}", headers={"X-VeriDiff-User": "random_stranger"}
        ).status_code
        == 403
    )
    rec = client.get(f"/api/v1/cleanups/{cleanup_id}")
    assert rec.status_code == 200
    assert rec.json()["status"] == "COMPLETED"

    # Project B remains completely unaffected after Project A cleanup (A09)
    assert client.get(f"/api/v1/projects/{pid_a}/results/{rid}/summary").status_code == 404
    assert client.post(f"/api/v1/projects/{pid_b}/cleanup-plan").status_code == 200


def test_lan_security_guard_and_cert_script_present(tmp_path: Path) -> None:
    """§7.1: Local forbids non-loopback; LAN requires TLS unless explicit --allow-insecure-lan-http."""
    with pytest.raises(NetworkSecurityError):
        validate_network_security(NetworkSecurityConfig(mode="local", host="0.0.0.0"))

    with pytest.raises(NetworkSecurityError):
        validate_network_security(NetworkSecurityConfig(mode="lan", host="192.168.10.25"))

    # Explicit insecure override succeeds and activates persistent UI banner flag
    app_insecure = create_app(
        data_dir=tmp_path / "lan_data",
        network_config=NetworkSecurityConfig(
            mode="lan", host="192.168.10.25", allow_insecure_lan_http=True
        ),
    )
    client = TestClient(app_insecure)
    assert client.get("/api/v1/capabilities").json()["insecure_lan_http"] is True

    # Offline cert script exists with LF line endings and IP SAN stanza
    script_path = Path(__file__).resolve().parents[1] / "tools" / "gen_lan_cert.sh"
    raw = script_path.read_bytes()
    assert b"\r\n" not in raw
    assert b"IP.1 = ${LAN_IP}" in raw
