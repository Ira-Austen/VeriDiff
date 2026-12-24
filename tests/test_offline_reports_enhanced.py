"""Tests for enhanced offline HTML/DOCX/CSV/JSON exports: visual overlays, table formula diffs, redaction, and history."""

from __future__ import annotations

import io
import json
from pathlib import Path

from docx import Document
from fastapi.testclient import TestClient
from openpyxl import Workbook
from PIL import Image, ImageDraw

from backend.main import create_app


def _upload(client: TestClient, pid: str, filename: str, data: bytes, role: str) -> str:
    sess = client.post(
        f"/api/v1/projects/{pid}/uploads",
        json={
            "filename": filename,
            "original_relpath": filename,
            "role": role,
            "total_bytes": len(data),
        },
    ).json()
    client.put(f"/api/v1/projects/{pid}/uploads/{sess['upload_id']}/chunks/0", content=data)
    return str(
        client.post(f"/api/v1/projects/{pid}/uploads/{sess['upload_id']}/complete").json()[
            "project_file_id"
        ]
    )


def _make_png(edited: bool = False) -> bytes:
    im = Image.new("RGB", (240, 180), color=(248, 248, 250))
    draw = ImageDraw.Draw(im)
    draw.rectangle((16, 16, 224, 164), outline=(30, 30, 35), width=3)
    draw.rectangle((36, 40, 110, 95), fill=(40, 110, 210))
    if edited:
        draw.rectangle((140, 80, 200, 130), fill=(220, 45, 45))
    buf = io.BytesIO()
    im.save(buf, format="PNG")
    return buf.getvalue()


def _make_xlsx(formula_changed: bool = False) -> bytes:
    wb = Workbook()
    ws = wb.active
    assert ws is not None
    ws.title = "Budget"
    ws.append(["ID", "Item", "Amount"])
    ws.append(["R1", "Server", 100])
    ws.append(["R2", "License", 250 if formula_changed else 200])
    ws.append(["TOTAL", "Sum", "=B2+C3" if formula_changed else "=SUM(C2:C3)"])
    # Also add a pure formula-only change row with same cached string
    ws.append(["NOTE", "SecretProjectAlpha", "=100+200" if formula_changed else 300])
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


def test_visual_diff_offline_html_and_docx_embed_overlays_and_stay_lazy(tmp_path: Path) -> None:
    """Visual pair_diff export embeds crimson diff overlay lazily in HTML & inline in DOCX, with history API."""
    app = create_app(data_dir=tmp_path / "data")
    with TestClient(app) as client:
        pid = client.post("/api/v1/projects", json={"name": "Visual Export Test"}).json()["project_id"]
        fid_a = _upload(client, pid, "img_old.png", _make_png(False), "reference")
        fid_b = _upload(client, pid, "img_new.png", _make_png(True), "target")

        job = client.post(
            f"/api/v1/projects/{pid}/jobs",
            json={
                "compare_mode": "pair_diff",
                "profile_id": "contract_diff",
                "inputs": [
                    {"project_file_id": fid_a, "role": "reference"},
                    {"project_file_id": fid_b, "role": "target"},
                ],
                "required_channels": ["visual"],
                "execute_sync": True,
            },
        )
        assert job.status_code == 202, job.text
        rid = job.json()["result_id"]

        # 1. HTML export
        exp_html = client.post(
            f"/api/v1/projects/{pid}/results/{rid}/exports", json={"format": "html"}
        ).json()
        dl_attach = client.get(exp_html["download_url"])
        assert dl_attach.status_code == 200
        assert "attachment" in dl_attach.headers.get("content-disposition", "")

        dl_inline = client.get(exp_html["download_url"] + "?inline=1")
        assert dl_inline.status_code == 200
        assert "inline" in dl_inline.headers.get("content-disposition", "")

        html_text = dl_inline.content.decode("utf-8")
        # Strict §6.3 & A13 invariants
        assert "<img " not in html_text
        assert "http://" not in html_text and "https://" not in html_text
        assert "打印 / 另存为 PDF" in html_text
        assert "curtain-stage" in html_text
        assert "overlay::" in html_text

        # Extract embedded JSON snapshot and validate visual_compare + overlay PNG
        marker = '<script type="application/json" id="veridiff-report-data">'
        start = html_text.index(marker) + len(marker)
        end = html_text.index("</script>", start)
        snap = json.loads(html_text[start:end].replace("<\\/", "</"))
        assert snap["pairs"][0]["input_a_name"] == "img_old.png"
        assert snap["pairs"][0]["input_b_name"] == "img_new.png"
        vis_ev = [e for e in snap["pairs"][0]["evidence"] if e.get("visual_compare")]
        assert vis_ev, "Expected visual_compare payload on visual diff evidence"
        ov_key = vis_ev[0]["visual_compare"]["overlay_key"]
        assert ov_key and ov_key in snap["images"]
        assert snap["images"][ov_key].startswith("data:image/png;base64,")
        assert vis_ev[0]["visual_compare"]["changed_pixels"] > 0

        # 2. DOCX archival export embeds overlay picture + readable names
        exp_docx = client.post(
            f"/api/v1/projects/{pid}/results/{rid}/exports", json={"format": "docx"}
        ).json()
        docx_bytes = client.get(exp_docx["download_url"]).content
        doc = Document(io.BytesIO(docx_bytes))
        full_txt = "\n".join(p.text for p in doc.paragraphs)
        assert "img_old.png ↔ img_new.png" in full_txt
        assert "视觉差异红框热区叠加图" in full_txt
        assert len(doc.inline_shapes) >= 3  # overlay + side A + side B

        # 3. Export history listing endpoint returns both frozen exports
        hist = client.get(f"/api/v1/projects/{pid}/results/{rid}/exports").json()
        assert len(hist["exports"]) == 2
        formats = {e["format"] for e in hist["exports"]}
        assert formats == {"html", "docx"}


def test_table_diff_offline_html_docx_and_redaction_controls(tmp_path: Path) -> None:
    """Table exports embed sheet/cell/formula diffs, and nested redaction dict scrubs text & metadata."""
    app = create_app(data_dir=tmp_path / "data")
    with TestClient(app) as client:
        pid = client.post("/api/v1/projects", json={"name": "Table Export Test"}).json()["project_id"]
        fid_a = _upload(client, pid, "budget_v1.xlsx", _make_xlsx(False), "reference")
        fid_b = _upload(client, pid, "budget_v2.xlsx", _make_xlsx(True), "target")

        job = client.post(
            f"/api/v1/projects/{pid}/jobs",
            json={
                "compare_mode": "pair_diff",
                "profile_id": "contract_diff",
                "inputs": [
                    {"project_file_id": fid_a, "role": "reference"},
                    {"project_file_id": fid_b, "role": "target"},
                ],
                "required_channels": ["text", "table"],
                "execute_sync": True,
            },
        )
        assert job.status_code == 202, job.text
        rid = job.json()["result_id"]

        # Unredacted JSON & HTML & DOCX & CSV
        exp_json = client.post(
            f"/api/v1/projects/{pid}/results/{rid}/exports", json={"format": "json"}
        ).json()
        snap = json.loads(client.get(exp_json["download_url"]).content.decode("utf-8"))
        tbl_rep = snap["pairs"][0]["table_report"]
        assert tbl_rep is not None
        assert tbl_rep["summary"]["changed_cells"] >= 2
        assert any(d.get("old_formula") or d.get("new_formula") for d in tbl_rep["sheets"][0]["diffs"])

        exp_html = client.post(
            f"/api/v1/projects/{pid}/results/{rid}/exports", json={"format": "html"}
        ).json()
        html_str = client.get(exp_html["download_url"]).content.decode("utf-8")
        assert "<img " not in html_str
        assert "http://" not in html_str and "https://" not in html_str
        assert "Budget" in html_str
        assert "=SUM(C2:C3)" in html_str

        exp_docx = client.post(
            f"/api/v1/projects/{pid}/results/{rid}/exports", json={"format": "docx"}
        ).json()
        doc = Document(io.BytesIO(client.get(exp_docx["download_url"]).content))
        assert any("表格差异汇总" in p.text for p in doc.paragraphs)

        exp_csv = client.post(
            f"/api/v1/projects/{pid}/results/{rid}/exports", json={"format": "csv"}
        ).json()
        csv_text = client.get(exp_csv["download_url"]).content.decode("utf-8-sig")
        assert "budget_v1.xlsx" in csv_text and "budget_v2.xlsx" in csv_text

        # Nested redaction payload scrubs sensitive text, formulas, and real filenames completely
        exp_red = client.post(
            f"/api/v1/projects/{pid}/results/{rid}/exports",
            json={
                "format": "json",
                "redaction": {
                    "include_text": False,
                    "include_metadata": False,
                    "include_images": False,
                    "include_annotations": False,
                },
            },
        ).json()
        red_raw = client.get(exp_red["download_url"]).content.decode("utf-8")
        assert "budget_v1.xlsx" not in red_raw
        assert "budget_v2.xlsx" not in red_raw
        assert "=SUM(C2:C3)" not in red_raw
        assert "SecretProjectAlpha" not in red_raw
        red_snap = json.loads(red_raw)
        assert red_snap["redaction"] == {
            "reveal_text": False,
            "reveal_metadata": False,
            "reveal_comments": False,
            "reveal_images": False,
        }
