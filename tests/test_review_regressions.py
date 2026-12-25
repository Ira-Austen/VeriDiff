"""审阅问题的端到端回归，覆盖上传、核查、恢复、归档和清理。"""

from __future__ import annotations

import io
import json
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest
import uvicorn
import yaml
from fastapi.testclient import TestClient
from openpyxl import Workbook
from PIL import Image
from reportlab.pdfgen.canvas import Canvas

from backend import main
from backend.adapters import mineru_adapter as mineru
from backend.adapters.pdf_adapter import PdfAdapter
from backend.core import runner
from backend.main import create_app
from tests.fixtures.synthetic_samples import make_contract_scan_image, make_tracked_changes_docx
from tests.test_m2a_delivery import _upload_folder_file


@pytest.fixture
def project(tmp_path):
    app = create_app(data_dir=tmp_path / "data")
    with TestClient(app) as client:
        pid = client.post("/api/v1/projects", json={"name": "回归测试"}).json()["project_id"]
        yield client, f"/api/v1/projects/{pid}"


def _file(project, data, name="file.txt", role="target", group=None, **options):
    client, url = project
    fid = _upload_folder_file(client, url.split("/")[-1], name, data, role=role, folder_group=group)
    return {"project_file_id": fid, "role": role, **options}


def _body(files, channels=("text",), mode="pair_diff", profile="contract_diff", **extra):
    return {
        "compare_mode": mode,
        "profile_id": profile,
        "required_channels": list(channels),
        "inputs": files,
        **extra,
    }


def _run(project, body):
    client, url = project
    job = client.post(url + "/jobs", json=body)
    assert job.status_code == 202, job.text
    assert job.json()["status"] == "SUCCEEDED", client.get(job.json()["status_url"]).json()
    base = url + "/results/" + job.json()["result_id"]
    summary = client.get(base + "/summary").json()
    (pair,) = client.get(base + "/matrix").json()["pairs"]
    evidence = client.get(f"{base}/pairs/{pair['pair_id']}/evidence").json()["evidence"]
    return base, summary, pair, evidence


def _png(image):
    stream = io.BytesIO()
    image.save(stream, format="PNG")
    return stream.getvalue()


def _pdf(*pages):
    stream = io.BytesIO()
    pdf = Canvas(stream)
    for lines in pages:
        for i, line in enumerate(lines.splitlines()):
            pdf.drawString(50, 750 - 25 * i, line)
        pdf.showPage()
    pdf.save()
    return stream.getvalue()


def _text_pair(project):
    return [_file(project, b"initial text", role="reference"), _file(project, b"changed text")]


def _stub_pdf_mineru(monkeypatch, *, headers: dict[int, list[dict]] | None = None):
    """用 PDFium 原生文本构造确定性 MinerU 区块，供无模型回归测试复用。"""
    monkeypatch.setattr(
        mineru, "verify_runtime", lambda *a, **kw: {"mineru": "4.4.6", "manifest_sha256": "regression"}
    )

    def parse(**kw):
        kw["check_active"]()
        out = []
        with PdfAdapter(kw["pdf"]) as adp:
            for pno in kw["pages"]:
                if headers and pno in headers:
                    blocks = headers[pno]
                else:
                    rep, _ = adp.inspect_for_mineru(pno)
                    blocks = [
                        {
                            "text": rep.native_text.strip(), "type": "text", "root": "text",
                            "index": 0, "path": [], "bbox": [0.05, 0.05, 0.95, 0.95],
                            "continues_prev": False,
                        }
                    ]
                out.append({"page": pno, "blocks": blocks})
        return mineru.MineruParseResult(pages=out, runtime={})

    monkeypatch.setattr(mineru, "parse_document", parse)


def test_score_diff_keeps_original_span_and_reports_complete_decimal(project):
    a = _file(project, "验收条款每项得1分，最高得19\n分。".encode(), "a.txt", "reference")
    b = _file(project, "验收条款每项得1.7分，最高得1\n8.7分。".encode(), "b.txt")
    _, _, _, ev = _run(project, _body([a, b], ["text", "critical_fields"]))
    scores = [e for e in ev if e["channel"] == "critical_fields"]
    assert all(e["field"] == "score" for e in scores)
    assert [(e["old"], e["new"]) for e in scores] == [("1", "1.7"), ("19", "1\n8.7")]
    assert "18.7 分" in scores[-1]["explanation"]


def test_small_visual_edit_and_folder_agree(project):
    client, url = project
    old, new = [
        _png(Image.fromarray(make_contract_scan_image(amount=value)))
        for value in ("120,000.00", "130,000.00")
    ]
    files = [
        _file(project, old, "old/quote.png", "reference", "old"),
        _file(project, new, "new/quote.png", "target", "new"),
    ]
    pairing = client.post(url + "/pairings", json={"action": "confirm", "confirmed_pairs": []})
    version = pairing.json()["pairing_version"]
    for body in (
        _body(files, ["visual"]),
        _body(files, ["visual"], "folder_pair_diff", pairing_version=version),
    ):
        base, summary, pair, evidence = _run(project, body)
        assert summary["outcome"] == pair["outcome"] == "CHANGES_FOUND"
        assert summary["fully_checked_units"] == 2
        assert [item["type"] for item in evidence] == ["VISUAL_DIFF"]
        assert all(anchor["extraction_id"] for anchor in evidence[0]["anchors"])
        preview = client.get(f"{base}/inputs/{pair['input_a_id']}/units/1/preview")
        assert preview.json()["image_data_uri"].startswith("data:image/png;base64,")
        overlay = client.get(f"{base}/pairs/{pair['pair_id']}/visual?page_a=1&page_b=1")
        assert overlay.status_code == 200
        assert f"{overlay.json()['changed_pixels']} 个像素" in evidence[0]["explanation"]


def test_overlay_preserves_one_level_change_and_frozen_range(project):
    client, _ = project
    image = Image.new("RGB", (128, 96), "white")
    a = _file(project, _png(image), "a.png", "reference")
    image.putpixel((1, 2), (254, 255, 255))
    b = _file(project, _png(image), "b.png")
    base, _, pair, evidence = _run(project, _body([a, b], ["visual"]))
    url = f"{base}/pairs/{pair['pair_id']}/visual"
    assert "有 1 个像素" in evidence[0]["explanation"]
    result = client.get(url + "?page_a=1&page_b=1")
    assert result.status_code == 200
    assert result.json()["changed_pixels"] == 1
    assert client.get(url + "?page_a=1&page_b=1").json()["cache_hit"] is True
    missing = client.get(url + "?page_a=1&page_b=2")
    assert missing.status_code == 404
    assert missing.json()["detail"]["code"] == "UNIT_NOT_FROZEN"


def test_visual_matches_verify_exact_pixels_and_flag_candidates(project):
    image = Image.new("RGB", (256, 200), "white")
    image.paste("navy", (30, 20, 110, 130))
    a = _file(project, _png(image), "a.png")
    for other in (image, image.transpose(Image.Transpose.ROTATE_90)):
        b = _file(project, _png(other), "b.png")
        _, summary, _, evidence = _run(
            project, _body([a, b], ["visual"], "all_to_all", "archive_dedup")
        )
        assert summary["outcome"] == "MATCHES_FOUND"
        assert evidence[0]["type"] == "MATCH_EXACT"
    image.putpixel((1, 1), (254, 255, 255))
    c = _file(project, _png(image), "c.png")
    _, summary, _, evidence = _run(
        project, _body([a, c], ["visual"], "all_to_all", "archive_dedup")
    )
    assert evidence[0]["type"] == "NEEDS_REVIEW"
    assert summary["outcome"] == "INCONCLUSIVE"
    assert summary["fully_checked_units"] == 0


def test_missing_visual_alignment_blocks_negative(project):
    files = [
        _file(project, _png(Image.new("RGB", (250, 200))), "a.png", "reference"),
        _file(project, _png(Image.new("RGB", (256, 200))), "b.png"),
    ]
    base, summary, pair, _ = _run(project, _body(files, ["visual"]))
    assert summary["outcome"] == pair["outcome"] == "INCONCLUSIVE"
    assert summary["fully_checked_units"] == pair["fully_checked_units"] == 0
    assert summary["gaps"][0]["reason"] == "VISUAL_ALIGNMENT_UNCERTAIN"
    client, _ = project
    result = client.get(f"{base}/pairs/{pair['pair_id']}/visual?page_a=1&page_b=1")
    assert result.status_code == 422
    assert result.json()["detail"]["code"] == "VISUAL_ALIGNMENT_UNCERTAIN"


def test_cross_medium_affine_visual_registration_and_guards(project):
    """§3.2 & A02: 跨尺寸/轻微偏移旋转扫描页自动仿射配准并持久化叠图与对齐 B 图；极端宽高比或不相关页安全拒绝。"""
    import numpy as np

    from backend.pipeline.visual import register_pages_affine

    base_arr = make_contract_scan_image(amount="120,000.00")
    changed_arr = make_contract_scan_image(amount="130,000.00")
    # 模拟扫描件：轻微高度缩放（+4px）、小角度倾斜 0.8°、平移 (+7, -5) 及局部红章
    stamped = changed_arr.copy()
    stamped[520:600, 760:840] = np.array([210, 40, 40], dtype=np.uint8)
    scan_pil = (
        Image.fromarray(stamped)
        .resize((base_arr.shape[1] + 2, base_arr.shape[0] + 4), Image.Resampling.BILINEAR)
        .rotate(0.8, resample=Image.Resampling.BILINEAR, fillcolor=(255, 255, 255))
        .transform(
            (base_arr.shape[1] + 2, base_arr.shape[0] + 4),
            Image.Transform.AFFINE,
            (1.0, 0.0, -7.0, 0.0, 1.0, 5.0),
            resample=Image.Resampling.BILINEAR,
            fillcolor=(255, 255, 255),
        )
    )
    scan_arr = np.asarray(scan_pil, dtype=np.uint8)

    # 1. 直接验证仿射配准指标与安全反例门禁
    reg, aligned_b, valid_mask = register_pages_affine(base_arr, scan_arr)
    assert reg.reliable is True and reg.method == "affine_block_ncc"
    assert reg.inliers >= 4 and (reg.reprojection_error_px or 0.0) <= 4.0
    assert reg.overlap_ratio >= 0.90 and reg.ncc_score >= 0.50
    assert aligned_b is not None and valid_mask is not None

    # 反例 A: 纵横比悬殊（横页 vs 竖页）必须拒绝
    landscape = np.rot90(base_arr, 1)
    bad_aspect, _, _ = register_pages_affine(base_arr, landscape)
    assert bad_aspect.reliable is False and bad_aspect.reason == "ASPECT_RATIO_MISMATCH"

    # 反例 B: 内容完全不同的两张不同尺寸纹理图必须拒绝
    rng = np.random.default_rng(42)
    noise = rng.integers(0, 255, size=(scan_arr.shape[0], scan_arr.shape[1], 3), dtype=np.uint8)
    bad_content, _, _ = register_pages_affine(base_arr, noise)
    assert bad_content.reliable is False

    # 2. 端到端 API 找异与持久化叠图/对齐 B 图缓存复用
    files = [
        _file(project, _png(Image.fromarray(base_arr)), "elec.png", "reference"),
        _file(project, _png(scan_pil), "scan.png", "target"),
    ]
    base, summary, pair, evidence = _run(project, _body(files, ["visual"]))
    assert summary["outcome"] == pair["outcome"] == "CHANGES_FOUND"
    assert summary["coverage"] == pair["coverage"] == "COMPLETE"
    assert [ev["type"] for ev in evidence] == ["VISUAL_DIFF"]
    assert "仿射配准" in evidence[0]["explanation"]

    client, _ = project
    ov1 = client.get(f"{base}/pairs/{pair['pair_id']}/visual?page_a=1&page_b=1")
    assert ov1.status_code == 200
    d1 = ov1.json()
    assert d1["cache_hit"] is False
    assert d1["changed_pixels"] > 0
    assert d1["registration"]["method"] == "affine_block_ncc"
    assert d1["registration"]["reliable"] is True
    assert d1["aligned_b_data_uri"].startswith("data:image/png;base64,")

    ov2 = client.get(f"{base}/pairs/{pair['pair_id']}/visual?page_a=1&page_b=1")
    assert ov2.status_code == 200
    assert ov2.json()["cache_hit"] is True
    assert ov2.json()["aligned_b_data_uri"] == d1["aligned_b_data_uri"]


def test_pdf_preserves_bare_numeric_line(project, monkeypatch):
    _stub_pdf_mineru(monkeypatch)
    files = [
        _file(project, _pdf("Total quantity\n1250"), "a.pdf", "reference"),
        _file(project, _pdf("Total quantity\n1350"), "b.pdf"),
    ]
    _, summary, _, evidence = _run(project, _body(files, ["text", "critical_fields"]))
    assert summary["outcome"] == "CHANGES_FOUND"
    assert any("1250" in (ev["old"] or "") for ev in evidence)


def test_xlsx_via_extensionless_object_storage(project):
    files = []
    for value, role in [(1200, "reference"), (1300, "target")]:
        workbook = Workbook()
        workbook.active["B2"] = value
        buf = io.BytesIO()
        workbook.save(buf)
        files.append(_file(project, buf.getvalue(), "data.xlsx", role))
    _, summary, _, _ = _run(project, _body(files))
    assert summary["outcome"] == "CHANGES_FOUND"


def test_invalid_roles_rejected_before_creation(project):
    client, url = project
    files = [_file(project, x, role="reference") for x in [b"one", b"two"]]
    for mode, profile in [
        ("pair_diff", "contract_diff"),
        ("all_to_all", "general"),
        ("one_to_many", "academic_report"),
    ]:
        response = client.post(url + "/jobs", json=_body(files, mode=mode, profile=profile))
        assert response.status_code == 422
        assert response.json()["detail"]["code"] == "INVALID_INPUT_ROLES"
    with client.app.state.db.read_connection() as conn:
        assert conn.execute("SELECT COUNT(*) FROM jobs").fetchone()[0] == 0


def test_cancel_during_match_and_failed_extraction(project, monkeypatch):
    client, url = project
    state = client.app.state
    body = _body(_text_pair(project))
    original = runner.diff_stitched_documents

    def cancel(*args, **kwargs):
        with state.db.read_connection() as conn:
            jid = conn.execute("SELECT job_id FROM jobs WHERE status = 'RUNNING'").fetchone()[0]
        state.writer.cancel_job(jid)
        return original(*args, **kwargs)

    monkeypatch.setattr(runner, "diff_stitched_documents", cancel)
    canceled = client.post(url + "/jobs", json=body).json()
    assert canceled["status"] == "CANCELED" and canceled["result_id"] is None
    assert canceled["run_epoch"] == 2

    def fail(*args, **kwargs):
        raise InterruptedError("synthetic failure")

    monkeypatch.setattr(runner, "load_text_document", fail)
    failed = client.post(url + "/jobs", json=body).json()
    assert failed["status"] == "FAILED" and failed["result_id"] is None
    assert client.get(failed["status_url"]).json()["error_code"] == "InterruptedError"
    assert "JOB_FAILED" in client.get(failed["status_url"] + "/events").text


def _wait_for_job(client, path):
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline:
        job = client.get(path).json()
        if job["status"] not in ("QUEUED", "RUNNING"):
            return job
        time.sleep(0.02)
    pytest.fail("后台任务超时")


def test_async_restart_and_resume(tmp_path, monkeypatch):
    root = tmp_path / "data"
    app = create_app(data_dir=root)
    with TestClient(app) as client:
        pid = client.post("/api/v1/projects", json={"name": "恢复"}).json()["project_id"]
        url = f"/api/v1/projects/{pid}"
        body = _body(_text_pair((client, url)), execute_sync=False)
        first = client.post(url + "/jobs", json=body).json()
        assert _wait_for_job(client, first["status_url"])["status"] == "SUCCEEDED"
        monkeypatch.setattr(app.state.runner, "submit", lambda jid: None)
        queued = client.post(url + "/jobs", json=body).json()
        running = client.post(url + "/jobs", json=body).json()
        app.state.writer.advance_job(running["job_id"], 1, "EXTRACT")
    with TestClient(create_app(data_dir=root)) as client:
        assert _wait_for_job(client, queued["status_url"])["status"] == "SUCCEEDED"
        paused = client.get(running["status_url"]).json()
        assert paused["status"] == "PAUSED" and paused["error_code"] == "SERVICE_INTERRUPTED"
        resumed = client.post(running["status_url"] + "/resume?execute_sync=false").json()
        assert resumed["run_epoch"] == 2
        assert _wait_for_job(client, running["status_url"])["result_id"]


def test_preview_pinned_to_revision_view(project, tmp_path):
    client, _ = project
    raw = make_tracked_changes_docx(tmp_path / "changes.docx").read_bytes()
    a = _file(project, raw, "a.docx", "reference")
    b = _file(project, raw, "b.docx")
    urls = []
    for view in ["original", "accepted"]:
        base, _, pair, _ = _run(project, _body([dict(a, selected_view=view), b]))
        urls.append(f"{base}/inputs/{pair['input_a_id']}/units/1/preview")
    assert "120000" in client.get(urls[0]).json()["text"]
    assert "180000" in client.get(urls[1]).json()["text"]
    assert client.get(urls[0].replace("/units/1/", "/units/2/")).status_code == 404


def _upload_parts(project):
    client, url = project
    uid = client.post(
        url + "/uploads", json={"filename": "q.txt", "total_bytes": 8, "chunk_size": 1}
    ).json()["upload_id"]
    path = f"{url}/uploads/{uid}"
    for i in range(8):
        assert client.put(f"{path}/chunks/{i}", content=bytes([65 + i])).status_code == 200
    return path


def test_replay_upload_and_concurrent_job_creation(project):
    client, url = project
    path = _upload_parts(project) + "/complete"
    done = client.post(path)
    assert done.status_code == 201 and done.json() == client.post(path).json()
    assert not list(client.app.state.store.data_root.rglob("*.bin"))
    files = [
        _file(project, b"abc", role="reference"),
        {"project_file_id": done.json()["project_file_id"], "role": "target"},
    ]
    headers = {"Idempotency-Key": "same-operation"}
    body = _body(files)

    def post():
        return client.post(url + "/jobs", headers=headers, json=body)

    with ThreadPoolExecutor(max_workers=4) as pool:
        tasks = [pool.submit(post) for _ in range(4)]
        replies = [task.result(timeout=10) for task in tasks]
    assert all(r.status_code == 202 and r.json() == replies[0].json() for r in replies)
    assert replies[0].json()["result_id"]
    with client.app.state.db.read_connection() as conn:
        assert conn.execute("SELECT COUNT(*) FROM jobs").fetchone()[0] == 1
    assert (
        client.post(url + "/jobs", headers=headers, json=dict(body, execute_sync=False)).status_code
        == 409
    )


def test_cleanup_checks_plan_and_counts_real_files(project):
    client, url = project
    store = client.app.state.store
    root = store.data_root
    raw = _pdf("Quantity: 123")
    files = [_file(project, raw, "a.pdf", "reference"), _file(project, raw, "b.pdf")]
    base, summary, pair, _ = _run(project, _body(files, ["visual"]))
    assert client.get(f"{base}/pairs/{pair['pair_id']}/visual?page_a=1&page_b=1").status_code == 200
    assert client.post(base + "/exports", json={"format": "json"}).status_code == 202
    tmp = store.job_temp_dir(summary["job_id"], 1) / "temp.dat"
    tmp.write_bytes(b"job")
    plan = client.post(url + "/cleanup-plan").json()
    _upload_parts(project)
    assert client.delete(url, params={"plan_version": plan["plan_version"]}).status_code == 409
    assert len(list((root / "staging").rglob("*.bin"))) == 8
    paths = [
        f
        for folder in ("staging", "domains", "jobs")
        for f in (root / folder).rglob("*")
        if f.is_file()
    ]
    assert any(p.name == "overlay.png" for p in paths)
    assert any(p.name == "report.json" for p in paths)
    other = client.post("/api/v1/projects", json={"name": "other"}).json()
    other_url = "/api/v1/projects/" + other["project_id"]
    _file((client, other_url), raw, "a.pdf")
    plan = client.post(url + "/cleanup-plan").json()
    result = client.delete(url, params={"plan_version": plan["plan_version"]}).json()
    assert result["status"] == "COMPLETED"
    assert result["receipt"]["cleaned"]["count"] == len(paths)
    assert not any(p.exists() for p in paths)
    assert any(p.is_file() for p in (root / "domains" / other["domain_id"] / "objects").rglob("*"))
    with client.app.state.db.read_connection() as conn:
        assert (
            conn.execute("SELECT COUNT(*) FROM upload_sessions WHERE status='ABORTED'").fetchone()[
                0
            ]
            == 1
        )
        assert (
            conn.execute(
                "SELECT COUNT(*) FROM extractions WHERE inline_text IS NOT NULL"
            ).fetchone()[0]
            == 0
        )


def test_cleanup_reports_failed_removals(project, monkeypatch):
    client, url = project
    _upload_parts(project)

    def fail(path):
        raise PermissionError(path)

    monkeypatch.setattr(client.app.state.store, "remove_file", fail)
    plan = client.post(url + "/cleanup-plan").json()
    result = client.delete(url, params={"plan_version": plan["plan_version"]}).json()
    assert result["status"] == "PARTIAL_FAILED"
    assert result["receipt"]["cleaned"]["count"] == 0
    assert result["receipt"]["failed_retry"]["count"] == 8


@pytest.mark.parametrize(("scope", "expected"), [("2", [2]), ("1-2", [1, 2])])
def test_match_anchors_follow_selected_physical_pages(project, monkeypatch, scope, expected):
    _stub_pdf_mineru(monkeypatch)
    raw = _pdf(
        "The first page has a single sentence which continues",
        "with enough unique words to find the matching page and range.",
    )
    files = [_file(project, raw, name, scope={"pages": scope}) for name in ["a.pdf", "b.pdf"]]
    _, summary, _, evidence = _run(project, _body(files, ["text"], "all_to_all", "general"))
    assert summary["outcome"] == "MATCHES_FOUND"
    anchors = evidence[0]["anchors"]
    for side in ["A", "B"]:
        assert [a["unit_index"] for a in anchors if a["side"] == side] == expected
        assert all(a["extraction_id"] and a["char_start"] < a["char_end"] for a in anchors)


def test_profile_version_and_nested_overrides(project):
    client, url = project
    files = _text_pair(project)
    for index, limit in enumerate([8, 11], 1):
        spec = {
            "profile_id": "review_test",
            "compare_mode": "pair_diff",
            "required_channels": ["text"],
            "matching": {"high_frequency_policy": "keep", "min_match_chars": limit},
            "docx": {"selected_view": "original"},
        }
        saved = client.post(url + "/profiles", json={"yaml_text": yaml.safe_dump(spec)})
        assert saved.status_code == 201 and saved.json()["profile_version"] == index
    body = _body(files, profile="review_test", overrides={"matching": {"detect_moves": False}})
    for version, limit in enumerate([8, 11], 1):
        _, summary, _, _ = _run(project, dict(body, profile_version=version))
        job = client.get(url + "/jobs/" + summary["job_id"]).json()
        frozen = json.loads(job["frozen_config_json"])
        assert frozen["matching"]["min_match_chars"] == limit
        assert frozen["matching"]["detect_moves"] is False
        assert frozen["matching"]["high_frequency_policy"] == "keep"
    assert client.post(url + "/jobs", json=dict(body, profile_version=3)).status_code == 422
    assert (
        client.post(
            url + "/jobs", json=dict(body, overrides={"matching": {"template_exclusion": True}})
        ).status_code
        == 422
    )


def test_summary_includes_ambiguous_moves(project):
    a = "第一条 合同价款为人民币 120,000.00 元整。\n第二条 违约责任：违约金为合同金额的 5%，违约方应当在七日内支付。\n第三条 税率约定：适用综合服务税率为 1.25%，期末统一结算。\n第四条 通用说明：双方应妥善保管技术资料。\n第五条 通用说明：双方应妥善保管技术资料。\n第六条 转包约束：未经同意，乙方不得转包。"
    b = "第一条 合同价款为人民币 120,000.00 元整。\n第三条 税率约定：适用综合服务税率为 125%，期未统一结算。\n第六条 转包约束：未经同意，乙方可以转包。\n第七条 通用说明：双方应妥善保管技术资料。\n第八条 通用说明：双方应妥善保管技术资料。\n第九条 违约责任：违约金为合同金额的 8%，违约方应当在七日内支付。"
    files = [_file(project, a.encode(), role="reference"), _file(project, b.encode())]
    _, summary, pair, _ = _run(project, _body(files))
    assert pair["metrics"]["ambiguous_move_count"] == 4
    assert summary["coverage"] == pair["coverage"] == "PARTIAL"


def test_fields_and_headers_checked_separately(project, monkeypatch):
    def blk(text, kind, index):
        return {
            "text": text, "type": kind, "root": kind, "index": index,
            "path": [], "bbox": [0.05, 0.05, 0.95, 0.95], "continues_prev": False,
        }

    _stub_pdf_mineru(
        monkeypatch,
        headers={
            1: [blk("Report title", "header", 0), blk("The contract rate is 15%.", "text", 1), blk("Page 1", "page_number", 2)],
            2: [blk("Report title", "header", 0), blk("Closing notes.", "text", 1), blk("Page 2", "page_number", 2)],
        },
    )
    raw = _pdf(
        "Report title\nThe contract rate is 15%.\nPage 1", "Report title\nClosing notes.\nPage 2"
    )
    files = [_file(project, raw, name) for name in ("a.pdf", "b.pdf")]
    _, summary, _, evidence = _run(
        project, _body(files, ["critical_fields", "header_footer"], "all_to_all", "general")
    )
    assert summary["coverage"] == "COMPLETE"
    assert {item["channel"] for item in evidence} == {"critical_fields", "header_footer"}
    assert all(anchor["extraction_id"] for item in evidence for anchor in item["anchors"])


def test_truncated_postings_cannot_produce_complete_summary(project):
    raw = b"match these exact repeated phrases in source documents. " * 30
    files = [_file(project, raw, name) for name in ("a.txt", "b.txt")]
    _, summary, pair, _ = _run(project, _body(files, ["text"], "all_to_all", "general"))
    assert pair["metrics"]["truncated_postings"] > 0
    assert summary["coverage"] == pair["coverage"] == "PARTIAL"


def test_cli_uses_config_and_device_overrides(tmp_path: Path, monkeypatch):
    config = tmp_path / "config.yaml"
    root = tmp_path / "custom"
    config.write_text(
        yaml.safe_dump(
            {
                "server": {"mode": "local", "host": "127.0.0.1", "port": 9012},
                "storage": {"data_dir": str(root), "sqlite_busy_timeout_ms": 1234},
                "device": {"mode": "auto", "intra_op_threads": 3, "inter_op_threads": 2},
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setenv("VERIDIFF_CONFIG", str(config))
    monkeypatch.delenv("VERIDIFF_MODE", raising=False)
    monkeypatch.setenv("VERIDIFF_DEVICE", "cpu")
    seen = {}

    def record(app, **kw):
        seen.update(app=app, **kw)

    monkeypatch.setattr(uvicorn, "run", record)
    main.cli()
    assert seen["port"] == 9012 and seen["host"] == "127.0.0.1"
    state = seen["app"].state
    assert state.db.busy_timeout_ms == 1234 and state.store.data_root == root
    initial_rt = state.runtime_settings.current()
    assert (initial_rt.intra_op_threads, initial_rt.inter_op_threads) == (3, 2)
    assert initial_rt.device_mode == "cpu"
    custom_models = tmp_path / "ext_models"
    monkeypatch.setenv("VERIDIFF_DEVICE", "gpu")
    monkeypatch.setenv("VERIDIFF_MINERU_MODEL_DIR", str(custom_models))
    main.cli()
    active = seen["app"].state.runtime_settings.current()
    assert active.device_mode == "gpu"
    assert active.mineru_model_dir == str(custom_models)
    monkeypatch.setenv("VERIDIFF_DEVICE", "unsupported")
    with pytest.raises(ValueError, match="unsupported"):
        main.cli()


def test_bidding_native_fast_path_skips_mineru_and_filters_similarity_noise(project, monkeypatch):
    """fast_similarity 下纯原生正文 PDF 走 PDFium 快速通道；无关标书不因否定词/条款编号误报串标。"""
    monkeypatch.setattr(
        mineru,
        "verify_runtime",
        lambda *a, **kw: {"mineru": "4.4.6", "manifest_sha256": "fastpath-test"},
    )
    called_pages: list[list[int]] = []

    def fail_if_called(**kw):
        called_pages.append(list(kw["pages"]))
        raise AssertionError(f"纯原生正文页不应触发 MinerU: {kw['pages']}")

    monkeypatch.setattr(mineru, "parse_document", fail_if_called)

    pdf_a = _pdf(
        "Section 1.1 General Rules 2017",
        "All contractors shall comply with alpha procurement guidelines carefully.",
    )
    pdf_b = _pdf(
        "Section 1.1 General Rules 2017",
        "Independent vendors prepare separate beta deliverables for evaluation.",
    )
    files = [_file(project, pdf_a, "bid_a.pdf"), _file(project, pdf_b, "bid_b.pdf")]
    _, summary, pair, evidence = _run(
        project,
        _body(files, ["text", "critical_fields", "visual"], "all_to_all", "bidding"),
    )
    assert called_pages == []
    assert summary["actual_backend"]["native_fast_path_pages"] == 4
    assert summary["actual_backend"]["mineru_pages"] == 0
    # 1.1 与 2017 不再误判为金额，无多余 critical_fields 误报
    assert not [e for e in evidence if e["channel"] == "critical_fields"]
    assert pair["coverage"] in ("COMPLETE", "PARTIAL")
