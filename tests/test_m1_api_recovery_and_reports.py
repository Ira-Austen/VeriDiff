"""M1 end-to-end tests: HTTP API, auth revocation, idempotency, crash recovery (A08), and offline reports (A13)."""

from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path

from fastapi.testclient import TestClient
from PIL import Image

from backend.adapters import mineru_adapter as mineru
from backend.adapters.pdf_adapter import PdfAdapter
from backend.main import create_app
from backend.report.exporters import (
    ExportRedactionPolicy,
    build_export_snapshot,
    render_csv_report,
    render_json_report,
    render_lazy_html_report,
)
from tests.fixtures.synthetic_samples import (
    make_mixed_image_amount_pdf,
    make_pure_electronic_pdf,
    make_tracked_changes_docx,
)


def _upload_file(client: TestClient, pid: str, filename: str, raw: bytes, role: str) -> str:
    sha = hashlib.sha256(raw).hexdigest()
    sess = client.post(
        f"/api/v1/projects/{pid}/uploads",
        json={
            "filename": filename,
            "total_bytes": len(raw),
            "chunk_size": max(len(raw), 1),
            "role": role,
            "expected_sha256": sha,
        },
    )
    assert sess.status_code == 201
    uid = sess.json()["upload_id"]
    # Idempotent chunk retry (put chunk 0 twice -> A12)
    for _ in range(2):
        put = client.put(
            f"/api/v1/projects/{pid}/uploads/{uid}/chunks/0",
            content=raw,
            headers={"X-Chunk-Sha256": sha},
        )
        assert put.status_code == 200
    done = client.post(f"/api/v1/projects/{pid}/uploads/{uid}/complete")
    assert done.status_code == 201
    return str(done.json()["project_file_id"])


def _stub_mineru(monkeypatch, extra_by_bytes: dict[bytes, str] | None = None) -> None:
    """在无模型 CI 环境下用确定性 MinerU 区块替代子进程推理（真实推理另由 test_mineru 覆盖）。"""
    monkeypatch.setattr(
        mineru, "verify_runtime", lambda *a, **kw: {"mineru": "4.4.6", "manifest_sha256": "stub"}
    )

    def parse(**kw):
        kw["check_active"]()
        pdf_path = kw["pdf"]
        raw = pdf_path.read_bytes() if pdf_path else b""
        out = []
        with PdfAdapter(pdf_path) as adp:
            for pno in kw["pages"]:
                rep, _ = adp.inspect_for_mineru(pno)
                text = rep.native_text.strip()
                if extra_by_bytes and raw in extra_by_bytes:
                    text = f"{text}\n{extra_by_bytes[raw]}".strip()
                out.append(
                    {
                        "page": pno,
                        "blocks": [
                            {
                                "text": text, "type": "text", "root": "text",
                                "index": 0, "path": [], "bbox": [0.05, 0.05, 0.95, 0.95],
                                "continues_prev": False,
                            }
                        ],
                    }
                )
        return mineru.MineruParseResult(pages=out, runtime={})

    monkeypatch.setattr(mineru, "parse_document", parse)


def test_a08_crash_pause_recovery_and_sse_last_event_id(tmp_path: Path, monkeypatch) -> None:
    """A08: Mid-job interruption -> resume skips committed work -> identical evidence + SSE Last-Event-ID."""
    _stub_mineru(monkeypatch)
    app = create_app(data_dir=tmp_path / "data")
    client = TestClient(app)

    proj = client.post("/api/v1/projects", json={"name": "Recovery Test"}).json()
    pid = proj["project_id"]

    pdf_a = make_pure_electronic_pdf(tmp_path / "a.pdf").read_bytes()
    docx_b = make_tracked_changes_docx(tmp_path / "b.docx").read_bytes()

    fid_a = _upload_file(client, pid, "a.pdf", pdf_a, "reference")
    fid_b = _upload_file(client, pid, "b.docx", docx_b, "target")

    # 测试接管调度，精确控制第一个单元提交后的中断时机。
    monkeypatch.setattr(app.state.runner, "submit", lambda jid: None)
    job_resp = client.post(
        f"/api/v1/projects/{pid}/jobs",
        json={
            "compare_mode": "pair_diff",
            "profile_id": "contract_diff",
            "profile_version": 1,
            "inputs": [
                {"project_file_id": fid_a, "role": "reference"},
                {"project_file_id": fid_b, "role": "target", "selected_view": "accepted"},
            ],
            "required_channels": ["text", "critical_fields", "visual"],
            "execute_sync": False,
        },
    )
    assert job_resp.status_code == 202
    jid = job_resp.json()["job_id"]

    # Interrupt right after unit #1 is committed -> job transitions to PAUSED
    res_before = app.state.runner.execute_job(jid, interrupt_after_units=1)
    assert res_before is None
    j_paused = client.get(f"/api/v1/projects/{pid}/jobs/{jid}").json()
    assert j_paused["status"] == "PAUSED"
    assert j_paused["run_epoch"] == 1

    # Capture SSE events up to pause
    sse_1 = client.get(f"/api/v1/projects/{pid}/jobs/{jid}/events").text
    ids_1 = [int(m) for m in re.findall(r"^id:\s*(\d+)$", sse_1, re.MULTILINE)]
    assert len(ids_1) >= 2
    last_id = ids_1[-1]

    # Resume via HTTP -> increments run_epoch to 2 and completes to FINAL result
    resumed = client.post(f"/api/v1/projects/{pid}/jobs/{jid}/resume")
    assert resumed.status_code == 202
    assert resumed.json()["run_epoch"] == 2
    rid = resumed.json()["result_id"]
    assert rid is not None

    # SSE Last-Event-ID replay returns ONLY strictly newer events with monotonic seq
    sse_2 = client.get(
        f"/api/v1/projects/{pid}/jobs/{jid}/events", headers={"Last-Event-ID": str(last_id)}
    ).text
    ids_2 = [int(m) for m in re.findall(r"^id:\s*(\d+)$", sse_2, re.MULTILINE)]
    assert ids_2 and min(ids_2) > last_id

    # Cross-format DOCX vs PDF with visual required explicitly records missing visual baseline gap (§1.2)
    summary = client.get(f"/api/v1/projects/{pid}/results/{rid}/summary").json()
    assert summary["availability"] == "FINAL"
    assert summary["coverage"] == "PARTIAL"
    assert summary["outcome"] == "CHANGES_FOUND"
    assert any(g["reason"] == "MISSING_VISUAL_BASELINE_CROSS_FORMAT" for g in summary["gaps"])

    # Run a fresh uninterrupted job with identical inputs and verify identical evidence types & texts
    job2 = client.post(
        f"/api/v1/projects/{pid}/jobs",
        json={
            "compare_mode": "pair_diff",
            "profile_id": "contract_diff",
            "profile_version": 1,
            "inputs": [
                {"project_file_id": fid_a, "role": "reference"},
                {"project_file_id": fid_b, "role": "target", "selected_view": "accepted"},
            ],
            "required_channels": ["text", "critical_fields", "visual"],
            "execute_sync": True,
        },
    ).json()
    m1 = client.get(f"/api/v1/projects/{pid}/results/{rid}/matrix").json()["pairs"][0]["pair_id"]
    m2 = client.get(f"/api/v1/projects/{pid}/results/{job2['result_id']}/matrix").json()["pairs"][0]["pair_id"]
    ev1 = client.get(f"/api/v1/projects/{pid}/results/{rid}/pairs/{m1}/evidence").json()["evidence"]
    ev2 = client.get(f"/api/v1/projects/{pid}/results/{job2['result_id']}/pairs/{m2}/evidence").json()["evidence"]
    assert [(e["type"], e["old"], e["new"]) for e in ev1] == [(e["type"], e["old"], e["new"]) for e in ev2]


def test_a13_idempotency_auth_revocation_concurrent_review_and_offline_reports(tmp_path: Path, monkeypatch) -> None:
    """A13 + §6.1/§6.3: Idempotency 409, member revoke 403, If-Match 412, lazy HTML (100+ imgs), CSV formula safety."""
    app = create_app(data_dir=tmp_path / "data")
    client = TestClient(app)

    pid = client.post("/api/v1/projects", json={"name": "Export & Auth"}).json()["project_id"]

    # Grant bob read/review, verify access, then revoke and verify immediate 403 (§7.1)
    assert (
        client.put(
            f"/api/v1/projects/{pid}/members/bob", json={"capabilities": ["read", "review"]}
        ).status_code
        == 200
    )

    # Text files containing spreadsheet formula payload (=SUM(A1)) and XSS payload (<script>)
    txt_a = "=SUM(A1)\n应付金额 120,000.00 元\n<script>alert(1)</script>\n".encode()
    txt_b = "=SUM(A1)\n应付金额 130,000.00 元\n+cmd|' /C calc'!A0\n".encode()
    fid_a = _upload_file(client, pid, "old.txt", txt_a, "reference")
    fid_b = _upload_file(client, pid, "new.txt", txt_b, "target")

    job_payload = {
        "compare_mode": "pair_diff",
        "profile_id": "contract_diff",
        "profile_version": 1,
        "inputs": [
            {"project_file_id": fid_a, "role": "reference"},
            {"project_file_id": fid_b, "role": "target"},
        ],
        "required_channels": ["text", "critical_fields"],
        "execute_sync": True,
    }
    # Idempotency-Key: same payload returns exact same job_id; different payload -> 409
    r1 = client.post(
        f"/api/v1/projects/{pid}/jobs",
        json=job_payload,
        headers={"Idempotency-Key": "idem-job-key-0001"},
    )
    r2 = client.post(
        f"/api/v1/projects/{pid}/jobs",
        json=job_payload,
        headers={"Idempotency-Key": "idem-job-key-0001"},
    )
    assert r1.status_code == 202 and r2.status_code == 202
    assert r1.json()["job_id"] == r2.json()["job_id"]

    diff_payload = {**job_payload, "profile_version": 2}
    r_conflict = client.post(
        f"/api/v1/projects/{pid}/jobs",
        json=diff_payload,
        headers={"Idempotency-Key": "idem-job-key-0001"},
    )
    assert r_conflict.status_code == 409

    rid = r1.json()["result_id"]
    pair_id = client.get(f"/api/v1/projects/{pid}/results/{rid}/matrix").json()["pairs"][0]["pair_id"]
    ev_list = client.get(f"/api/v1/projects/{pid}/results/{rid}/pairs/{pair_id}/evidence").json()["evidence"]
    target_eid = ev_list[0]["evidence_id"]

    # Concurrent review: bob reviews v1 -> succeeds (v2); second reviewer with stale If-Match: 1 -> 412 (A13)
    rev_ok = client.patch(
        f"/api/v1/projects/{pid}/results/{rid}/evidence/{target_eid}/review",
        json={"review_status": "CONFIRMED", "comment": "Bob confirmed"},
        headers={"X-VeriDiff-User": "bob", "If-Match": "1"},
    )
    assert rev_ok.status_code == 200
    assert rev_ok.json()["review_version"] == 2

    rev_stale = client.patch(
        f"/api/v1/projects/{pid}/results/{rid}/evidence/{target_eid}/review",
        json={"review_status": "IGNORED", "comment": "Stale overwrite"},
        headers={"If-Match": "1"},
    )
    assert rev_stale.status_code == 412

    # Export JSON & CSV at review_cutoff_seq=1, then review again -> old export stays immutable!
    exp_csv = client.post(
        f"/api/v1/projects/{pid}/results/{rid}/exports", json={"format": "csv"}
    ).json()
    assert exp_csv["review_cutoff_seq"] == 1
    csv_text = client.get(exp_csv["download_url"]).content.decode("utf-8-sig")
    # Formula injection starting with '+' must be neutralized with leading single quote (§6.3 & A13)
    assert "'+cmd|" in csv_text

    # Redacted JSON export must strip raw text completely (§6.3)
    exp_redacted = client.post(
        f"/api/v1/projects/{pid}/results/{rid}/exports",
        json={"format": "json", "reveal_text": False, "reveal_comments": False},
    ).json()
    redacted_json = json.loads(client.get(exp_redacted["download_url"]).content.decode("utf-8"))
    assert "130,000.00" not in json.dumps(redacted_json, ensure_ascii=False)
    assert redacted_json["pairs"][0]["evidence"][0]["old"] == "[REDACTED]"

    # Update review after export -> previously exported file retains old cutoff
    client.patch(
        f"/api/v1/projects/{pid}/results/{rid}/evidence/{target_eid}/review",
        json={"review_status": "IGNORED", "comment": "After export"},
        headers={"If-Match": "2"},
    )
    csv_after = client.get(exp_csv["download_url"]).content.decode("utf-8-sig")
    assert csv_after == csv_text

    # Lazy-loading HTML with 120 embedded Base64 images -> ZERO eager <img> tags, ZERO external URLs (A13)
    import io

    buf = io.BytesIO()
    Image.new("RGB", (16, 16), color=(120, 140, 160)).save(buf, format="PNG")
    tiny_png = buf.getvalue()
    extra_imgs = {f"crop_{i:03d}.png": tiny_png for i in range(120)}
    snap, _ = build_export_snapshot(
        app.state.db, app.state.store, project_id=pid, result_id=rid, extra_images=extra_imgs
    )
    html_str = render_lazy_html_report(snap).decode("utf-8")
    assert '<script type="application/json" id="veridiff-report-data">' in html_str
    assert "<img " not in html_str  # Zero eager <img> in static HTML DOM!
    assert "http://" not in html_str and "https://" not in html_str  # Zero external CDN links!
    assert "crop_119.png" in html_str
    # Verify </script> breakout is safely escaped
    assert "<script>alert(1)</script>" not in html_str

    # Revoke bob -> immediate 403 on read
    assert client.delete(f"/api/v1/projects/{pid}/members/bob").status_code == 204
    assert (
        client.get(
            f"/api/v1/projects/{pid}/results/{rid}/summary", headers={"X-VeriDiff-User": "bob"}
        ).status_code
        == 403
    )

    # Dry-run recalculation scopes (§5.3)
    dry1 = client.post(
        f"/api/v1/projects/{pid}/results/{rid}/recalculate",
        json={"dry_run": True, "config_diff": {"exclude_phrases": ["测试"]}},
    ).json()
    assert "EXTRACT" in dry1["reusable_stages"]
    assert "MATCH" in dry1["affected_stages"]

    # End-to-end mixed PDF pair_diff via HTTP API (verifying MinerU + visual channel!)
    mpdf_a = make_mixed_image_amount_pdf(tmp_path / "mp_a.pdf", image_amount="120,000.00").read_bytes()
    mpdf_b = make_mixed_image_amount_pdf(tmp_path / "mp_b.pdf", image_amount="130,000.00").read_bytes()
    _stub_mineru(monkeypatch, {mpdf_a: "TOTAL: 120,000.00", mpdf_b: "TOTAL: 130,000.00"})
    mfid_a = _upload_file(client, pid, "mp_a.pdf", mpdf_a, "reference")
    mfid_b = _upload_file(client, pid, "mp_b.pdf", mpdf_b, "target")
    mjob = client.post(
        f"/api/v1/projects/{pid}/jobs",
        json={
            "compare_mode": "pair_diff",
            "profile_id": "contract_diff",
            "profile_version": 1,
            "inputs": [
                {"project_file_id": mfid_a, "role": "reference"},
                {"project_file_id": mfid_b, "role": "target"},
            ],
            "required_channels": ["text", "critical_fields", "visual"],
            "execute_sync": True,
        },
    ).json()
    mrid = mjob["result_id"]
    mpair = client.get(f"/api/v1/projects/{pid}/results/{mrid}/matrix").json()["pairs"][0]["pair_id"]
    mev = client.get(f"/api/v1/projects/{pid}/results/{mrid}/pairs/{mpair}/evidence").json()["evidence"]
    assert any(e["old"] and "120,000.00" in e["old"] and e["new"] and "130,000.00" in e["new"] for e in mev)
    assert any(e["channel"] == "critical_fields" and e["field"] == "amount" for e in mev)

    # Also verify HTML report export via API works cleanly
    exp_html = client.post(
        f"/api/v1/projects/{pid}/results/{mrid}/exports", json={"format": "html"}
    ).json()
    dl_html = client.get(exp_html["download_url"])
    assert dl_html.status_code == 200
    assert "VeriDiff 离线核查报告" in dl_html.text

    # Sanity-check root offline frontend serves with zero external URLs
    root_resp = client.get("/")
    assert root_resp.status_code == 200
    assert "VeriDiff" in root_resp.text
    assert "http://" not in root_resp.text and "https://" not in root_resp.text

    # Keep render_json_report import exercised
    assert b"result_id" in render_json_report(snap)
    assert ExportRedactionPolicy().reveal_text is True
    assert b"result_id" in render_csv_report(snap)
