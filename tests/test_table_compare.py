"""Priority 1 verification: XLSX/CSV cell-level dual-channel (value + formula) table diff and Chinese explanations."""

from __future__ import annotations

import io
from pathlib import Path

from fastapi.testclient import TestClient
from openpyxl import Workbook

from backend.main import create_app


def _make_workbook_bytes(variant: str) -> bytes:
    wb = Workbook()
    ws = wb.active
    ws.title = "报价明细"
    ws.append(["物料编码", "名称", "数量", "单价", "小计"])
    if variant == "old":
        ws.append(["M-001", "光学镜头", 10, 1200, "=C2*D2"])
        ws.append(["M-002", "工业相机", 5, 3600, "=C3*D3"])
        ws.append(["M-003", "校准光源", 8, 800, 6400])
        ws.append(["合计", "", "", "", "=SUM(E2:E4)"])
    else:
        # M-001 unchanged, inserted M-001B in middle, M-002 unit price changed, M-003 same value but formula added!
        ws.append(["M-001", "光学镜头", 10, 1200, "=C2*D2"])
        ws.append(["M-001B", "防尘滤镜", 10, 260, "=C3*D3"])
        ws.append(["M-002", "工业相机", 5, 3900, "=C4*D4"])
        ws.append(["M-003", "校准光源", 8, 800, "=C5*D5"])
        ws.append(["合计", "", "", "", "=SUM(E2:E5)"])
        ws2 = wb.create_sheet("新增附表")
        ws2.append(["备注项", "说明"])
        ws2.append(["质保", "36个月原厂质保"])

    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


def _upload(client: TestClient, pid: str, filename: str, data: bytes, role: str) -> str:
    sess = client.post(
        f"/api/v1/projects/{pid}/uploads",
        json={"filename": filename, "original_relpath": filename, "role": role, "total_bytes": len(data)},
    ).json()
    client.put(f"/api/v1/projects/{pid}/uploads/{sess['upload_id']}/chunks/0", content=data)
    done = client.post(f"/api/v1/projects/{pid}/uploads/{sess['upload_id']}/complete").json()
    return done["project_file_id"]


def test_xlsx_cell_level_diff_value_formula_and_tables_api(tmp_path: Path) -> None:
    app = create_app(data_dir=tmp_path / "data")
    with TestClient(app) as client:
        caps = client.get("/api/v1/capabilities").json()
        assert caps["channels"]["table"]["available"] is True

        pid = client.post("/api/v1/projects", json={"name": "Table Compare"}).json()["project_id"]
        f_a = _upload(client, pid, "quote_v1.xlsx", _make_workbook_bytes("old"), "reference")
        f_b = _upload(client, pid, "quote_v2.xlsx", _make_workbook_bytes("new"), "target")

        job = client.post(
            f"/api/v1/projects/{pid}/jobs",
            json={
                "compare_mode": "pair_diff",
                "profile_id": "contract_diff",
                "inputs": [
                    {"project_file_id": f_a, "role": "reference"},
                    {"project_file_id": f_b, "role": "target"},
                ],
                "required_channels": ["text", "table"],
                "execute_sync": True,
            },
        )
        assert job.status_code == 202, job.text
        rid = job.json()["result_id"]
        assert rid

        pair = client.get(f"/api/v1/projects/{pid}/results/{rid}/matrix").json()["pairs"][0]
        tbl_sum = pair["metrics"]["table_summary"]
        assert tbl_sum["sheets_compared"] == 1
        assert tbl_sum["sheets_only_b"] == ["新增附表"]
        assert tbl_sum["added_rows"] >= 1
        assert tbl_sum["changed_cells"] >= 2

        evidence = client.get(
            f"/api/v1/projects/{pid}/results/{rid}/pairs/{pair['pair_id']}/evidence"
        ).json()["evidence"]
        table_evs = [e for e in evidence if e["channel"] == "table"]
        assert len(table_evs) >= 4
        # Ensure all text & table explanations are cleanly localized in Chinese (no legacy English stubs)
        for ev in evidence:
            assert "Aligned paragraph modified" not in ev["explanation"]
            assert "Paragraph deleted" not in ev["explanation"]
            assert "Paragraph inserted" not in ev["explanation"]

        # Interactive /tables API with auto key-column detection (column 1 = 物料编码)
        tables_auto = client.get(
            f"/api/v1/projects/{pid}/results/{rid}/pairs/{pair['pair_id']}/tables?align_mode=auto"
        ).json()
        assert tables_auto["has_tables"] is True
        assert len(tables_auto["sheets"]) == 2
        main_sheet = tables_auto["sheets"][0]
        assert main_sheet["title"] == "报价明细"
        assert main_sheet["key_col"] == 1
        # Verify M-002 aligned across row shift (row 3 in A ↔ row 4 in B) and caught unit price 3600 -> 3900
        m002_rows = [
            r for r in main_sheet["rows"]
            if r["row_a"] == 3 and r["row_b"] == 4
        ]
        assert len(m002_rows) == 1
        price_cell = m002_rows[0]["cells"][3]  # column D (index 3)
        assert price_cell["status"] == "mod"
        assert price_cell["a"]["value"] == "3600"
        assert price_cell["b"]["value"] == "3900"

        # Verify sequence alignment override works too
        tables_seq = client.get(
            f"/api/v1/projects/{pid}/results/{rid}/pairs/{pair['pair_id']}/tables?align_mode=sequence"
        ).json()
        assert tables_seq["sheets"][0]["key_col"] is None


def test_csv_cell_level_diff_and_localized_field_explanations(tmp_path: Path) -> None:
    app = create_app(data_dir=tmp_path / "data")
    with TestClient(app) as client:
        pid = client.post("/api/v1/projects", json={"name": "CSV Compare"}).json()["project_id"]
        csv_a = "SKU,名称,金额\nA-1,模块一,1000元\nA-2,模块二,2000元\n".encode()
        csv_b = "SKU,名称,金额\nA-1,模块一,1000元\nA-2,模块二,2500元\nA-3,模块三,800元\n".encode()
        f_a = _upload(client, pid, "items_old.csv", csv_a, "reference")
        f_b = _upload(client, pid, "items_new.csv", csv_b, "target")

        job = client.post(
            f"/api/v1/projects/{pid}/jobs",
            json={
                "compare_mode": "pair_diff",
                "profile_id": "contract_diff",
                "inputs": [
                    {"project_file_id": f_a, "role": "reference"},
                    {"project_file_id": f_b, "role": "target"},
                ],
                "required_channels": ["text", "critical_fields", "table"],
                "execute_sync": True,
            },
        ).json()
        rid = job["result_id"]
        pair = client.get(f"/api/v1/projects/{pid}/results/{rid}/matrix").json()["pairs"][0]
        tables = client.get(
            f"/api/v1/projects/{pid}/results/{rid}/pairs/{pair['pair_id']}/tables"
        ).json()
        assert tables["has_tables"] is True
        assert tables["summary"]["changed_cells"] == 1
        assert tables["summary"]["added_rows"] == 1

        evs = client.get(
            f"/api/v1/projects/{pid}/results/{rid}/pairs/{pair['pair_id']}/evidence"
        ).json()["evidence"]
        field_evs = [e for e in evs if e["channel"] == "critical_fields"]
        assert any("金额变化" in e["explanation"] or "金额新增" in e["explanation"] for e in field_evs)
