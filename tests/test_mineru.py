"""MinerU 的接口、物理来源和任务回归。末尾的本地推理用例需要可选环境。"""

from __future__ import annotations

import base64
import io
import json
import subprocess
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pytest
from PIL import Image
from reportlab.lib.utils import ImageReader
from reportlab.pdfbase.pdfdoc import PDFArray, PDFDictionary, PDFName, PDFObjectReference
from reportlab.pdfgen.canvas import Canvas

from backend.adapters import mineru_adapter as mineru
from backend.adapters.pdf_adapter import PdfAdapter, PdfAnnotation, _annotation_review_keys
from backend.core import runner
from backend.pipeline.diff import diff_stitched_documents
from backend.pipeline.fields import extract_critical_fields
from backend.pipeline.similarity import (
    SimilarityDocInput,
    find_template_excluded_intervals,
    run_similarity_analysis,
)
from backend.pipeline.table_fields import align_table_breaks
from tests.fixtures.synthetic_samples import make_contract_scan_image, make_pricing_schedule
from tests.test_review_regressions import _body, _file, _pdf, _run
from tests.verify_mineru_bids import LOCATION

pytest_plugins = ["tests.test_review_regressions"]

ENGINE = {"ocr": {"engine": "mineru", "enabled": True}}
TEXT = "双方应当严格按照合同条款履行全部责任并提交完工验收证明及项目审计报告。"


def _block(text, kind="text", index=0, **extra):
    return {
        "text": text,
        "type": kind,
        "root": kind,
        "index": index,
        "path": [],
        "bbox": [0.1, 0.2, 0.9, 0.3],
        "continues_prev": False,
    } | extra


def _page(number, *blocks):
    return {"page": number, "blocks": list(blocks), "display_width": 600, "display_height": 800}


def _join(prev, **updates):
    return {"prev": prev, "trim": False, "separator": "", **updates}


def _similarity(project, data=None, pages="1", suffix="pdf"):
    if data is None:
        data = _pdf("first", "second", "third")
    inputs = [
        _file(
            project,
            data,
            f"{name}.{suffix}",
            scope={"pages": pages},
        )
        for name in ("a", "b")
    ]
    return _body(inputs, mode="all_to_all", profile="bidding", overrides=ENGINE)


@pytest.fixture
def sdk(monkeypatch):
    calls = []

    def parse(**kw):
        kw["check_active"]()
        calls.append((kw["tier"], kw["pages"], list(kw["frames"])))
        return mineru.MineruParseResult(
            pages=[_page(i, _block(TEXT)) for i in kw["pages"]], runtime={}
        )

    monkeypatch.setattr(
        mineru, "verify_runtime", lambda *a, **kw: {"mineru": "4.4.6", "manifest_sha256": "demo"}
    )
    monkeypatch.setattr(mineru, "parse_document", parse)
    return calls


def test_engine_validation_and_no_implicit_fallback(project, tmp_path, monkeypatch):
    client, url = project
    body = _similarity(project)
    monkeypatch.setattr(mineru, "RUNTIME", tmp_path / "absent")
    assert not client.get("/api/v1/capabilities").json()["mineru"]["available"]
    for config in ({"engine": "unknown"}, {"engine": "mineru", "enabled": False}):
        result = client.post(url + "/jobs", json=dict(body, overrides={"ocr": config}))
        assert result.status_code == 422 and "INVALID_PROFILE" in result.text
    missing = client.post(url + "/jobs", json=body)
    assert missing.status_code == 422 and "MINERU_UNAVAILABLE" in missing.text
    _, summary, _, _ = _run(project, dict(body, required_channels=["visual"]))
    assert summary["actual_backend"]["ocr_engine"] == "none"


def test_scope_tier_and_cache_isolation(project, sdk, monkeypatch):
    body = _similarity(project, pages="1,3")
    for _ in range(2):
        _, summary, _, events = _run(project, body)
        assert summary["coverage"] == "COMPLETE" and summary["fully_checked_units"] == 4
        assert summary["actual_backend"]["tier"] == "flash"
        assert summary["actual_backend"]["ocr_engine"] == "mineru"
        assert events and all(
            len({a["unit_index"] for a in e["anchors"] if a["side"] == side}) == 1
            for e in events
            for side in ("A", "B")
        )
        assert {a["unit_index"] for e in events for a in e["anchors"]} == {1, 3}
    assert sdk == [("flash", [1, 3], [])]
    _run(project, dict(body, quality_tier="strict_audit"))
    assert sdk[-1] == ("basic", [1, 3], [])
    for item in body["inputs"]:
        item["scope"] = {"pages": "1-3"}
    _run(project, body)
    assert sdk[-1] == ("flash", [1, 2, 3], [])
    monkeypatch.setattr(
        mineru, "verify_runtime", lambda *a, **kw: {"mineru": "4.4.6", "manifest_sha256": "other"}
    )
    _run(project, body)
    assert len(sdk) == 4


def test_mineru_report_anchors_and_redaction(project, sdk):
    client, url = project
    caps = client.get("/api/v1/capabilities").json()
    assert caps["mineru"]["available"] and caps["channels"]["table"]["available"]
    data = _pdf("first", "second")
    inputs = [_file(project, data, f"private-{i}.pdf", scope={"pages": "2"}) for i in range(3)]
    body = _body(inputs, ("text", "visual"), "all_to_all", "bidding", overrides=ENGINE)
    job = client.post(url + "/jobs", json=body).json()
    assert job["status"] == "SUCCEEDED"
    base = f"{url}/results/{job['result_id']}"

    def export(**options):
        result = client.post(base + "/exports", json={"format": "json", **options})
        assert result.status_code == 202, result.text
        return client.get(result.json()["download_url"]).json()

    full = export()
    assert full["actual_backend"]["ocr_engine"] == "mineru"
    assert full["images"] and full["summary"]["shared_groups"]
    assert all(g["snippet"] in TEXT for g in full["summary"]["shared_groups"])
    assert len(full["pairs"]) == 3
    for pair in full["pairs"]:
        live = client.get(f"{base}/pairs/{pair['pair_id']}/evidence").json()["evidence"]
        by_id = {e["evidence_id"]: e for e in live}
        (match,) = [e for e in pair["evidence"] if e["channel"] == "text"]
        anchors = by_id[match["evidence_id"]]["anchors"]
        assert len(match["anchors"]) == len(anchors) == 2
        for saved, actual in zip(match["anchors"], anchors, strict=True):
            assert saved == {key: actual[key] for key in saved}
            assert saved["unit_index"] == 2 and saved["extraction_id"]
            assert saved["logical_path"] == "mineru/text/0"
            assert len(json.loads(saved["polygon_json"])) == 4

    hidden = export(
        reveal_text=False, reveal_metadata=False, reveal_images=False, reveal_comments=False
    )
    encoded = json.dumps(hidden, ensure_ascii=False)
    assert not hidden["images"] and "data:image" not in encoded and "private-" not in encoded
    assert TEXT not in encoded and "mineru/text/" not in encoded
    for group in full["summary"]["shared_groups"]:
        assert group["snippet"] not in encoded
    for pair in hidden["pairs"]:
        for event in pair["evidence"]:
            assert event["old"] == event["new"] == "[REDACTED]"
            assert not event["image_keys"] and not event["reviews"]
            for anchor in event["anchors"]:
                assert anchor["extraction_id"] is None and anchor["logical_path"] is None
                assert anchor["unit_index"] == 2


def test_pause_and_resume_freeze_environment(project, sdk, monkeypatch):
    client, url = project
    app = client.app.state
    monkeypatch.setattr(app.runner, "submit", lambda jid: None)
    body = dict(_similarity(project, pages="1-2"), execute_sync=False)
    jid = client.post(url + "/jobs", json=body).json()["job_id"]
    assert app.runner.execute_job(jid, interrupt_after_units=1) is None
    base = f"{url}/jobs/{jid}"
    assert client.get(base).json()["status"] == "PAUSED"
    response = client.post(base + "/resume").json()
    assert response["run_epoch"] == 2 and response["result_id"]
    assert len(app.writer.get_committed_work_scopes(jid, "EXTRACT")) == 4
    assert sdk == [("flash", [1, 2], [])] * 2

    jid = client.post(url + "/jobs", json=body).json()["job_id"]
    monkeypatch.setattr(mineru, "verify_runtime", lambda *a, **kw: {"mineru": "changed"})
    assert app.runner.execute_job(jid) is None
    status = client.get(f"{url}/jobs/{jid}").json()
    assert status["error_code"] == "MineruUnavailableError" and status["status"] == "FAILED"


def test_cancel_and_worker_failure_do_not_publish(project, sdk, monkeypatch):
    client, url = project
    app = client.app.state
    body = _similarity(project)

    def cancel(**kw):
        with app.db.read_connection() as conn:
            jid = conn.execute("SELECT job_id FROM jobs WHERE status='RUNNING'").fetchone()[0]
        app.writer.cancel_job(jid)
        kw["check_active"]()
        pytest.fail("工作进程应结束")

    def fail(**kw):
        raise mineru.MineruParseError("测试中断")

    for func, expected in ((cancel, "CANCELED"), (fail, "FAILED")):
        monkeypatch.setattr(mineru, "parse_document", func)
        result = client.post(url + "/jobs", json=body).json()
        assert result["status"] == expected and result["result_id"] is None


def test_empty_visible_page_review_persists(project, sdk, monkeypatch):
    body = _similarity(project)

    def empty(**kw):
        sdk.append(kw["pages"])
        return mineru.MineruParseResult(pages=[_page(1, _block("1", "page_number"))], runtime={})

    monkeypatch.setattr(mineru, "parse_document", empty)
    for _ in range(2):
        _, summary, pair, ev = _run(project, body)
        assert summary["outcome"] == "INCONCLUSIVE" and not ev
        assert pair["fully_checked_units"] == 0
        assert [g["reason"] for g in pair["gaps"]] == ["MINERU_NO_BODY_WITH_VISIBLE_CONTENT"] * 2
    assert sdk == [[1]]


def test_multiple_review_reasons_count_once_and_survive_cache(project, sdk, monkeypatch):
    def parse(**kw):
        sdk.append(kw["pages"])
        return mineru.MineruParseResult(
            pages=[
                _page(
                    1,
                    _block(TEXT, "table_body", table_grid_review=True),
                    _block("", "image_body", 1, sub_type="seal"),
                ),
                _page(2, _block(TEXT)),
            ],
            runtime={},
        )

    monkeypatch.setattr(mineru, "parse_document", parse)
    body = _similarity(project, pages="1-2")
    body["overrides"] = {"ocr": {"engine": "mineru", "enabled": True, "smart_tier_upgrade": "off"}}
    for _ in range(2):
        _, summary, pair, _ = _run(project, body)
        assert summary["fully_checked_units"] == pair["fully_checked_units"] == 2
        assert len(summary["gaps"]) == 6
        assert {g["reason"] for g in summary["gaps"]} == {
            "MINERU_TABLE_GRID_REVIEW",
            "MINERU_SEAL_REVIEW",
            "MINERU_SEAL_OVERLAP_REVIEW",
        }
    assert sdk == [[1, 2]]


def _annotated_pdf():
    stream = io.BytesIO()
    pdf = Canvas(stream, pagesize=(300, 400))
    for page in range(1, 5):
        pdf.drawString(30, 310, "Synthetic contract")
        if page != 3:
            pdf.linkURL(
                "https://example.invalid/private",
                (30, 300, 150, 320),
                thickness=2 if page == 4 else 0,
            )
        if page == 2:
            pdf.textAnnotation("private note", Rect=(30, 320, 165, 350))
        if page == 3:
            pdf.drawString(30, 280, "hidden", mode=3)
        pdf.showPage()
    pdf.save()
    return stream.getvalue()


@pytest.mark.parametrize("visual", [False, True])
def test_mineru_pdf_annotations_survive_cache_and_preview(project, sdk, visual):
    client, _ = project
    body = _similarity(project, _annotated_pdf(), pages="1-4")
    if visual:
        body["required_channels"].append("visual")
    for _ in range(2):
        base, summary, pair, _ = _run(project, body)
        assert summary["fully_checked_units"] == pair["fully_checked_units"] == 2
        assert {(g["page"], g["reason"]) for g in summary["gaps"] if g["channel"] == "text"} == {
            (2, "MINERU_PDF_ANNOTATION_REVIEW"),
            (3, "MINERU_PDF_INVISIBLE_TEXT_REVIEW"),
            (4, "MINERU_PDF_LINK_REVIEW"),
        }
        url = f"{base}/inputs/{pair['input_a_id']}/units/2/preview"
        preview = client.get(url).json()
        assert preview["image_data_uri"] and preview["text"] == TEXT
        assert "private" not in json.dumps(preview["pdf_annotations"])
        link, note = preview["pdf_annotations"]
        assert link["kind"] == "link" and note["kind"] == "annotation"
        assert preview["annotation_pixels_changed"] is True
        assert note["bbox"] == pytest.approx([0.1, 0.15, 1 / 6, 0.2])
        plain = client.get(url + "?view=plain").json()
        assert plain["view"] == "plain" and plain["text"] == preview["text"]
        assert plain["image_data_uri"] and plain["image_data_uri"] != preview["image_data_uri"]
        assert client.get(url + "?view=ocr").status_code == 422
        assert client.get(url.replace("/2/", "/3/") + "?view=plain").status_code == 422
        assert client.get(url).json() == preview
    assert sdk == [("flash", [1, 2, 3, 4], [])]


def _repeated_annotations():
    stream = io.BytesIO()
    pdf = Canvas(stream, pagesize=(300, 400))
    for n in range(1, 10):
        pdf.drawString(30, 360, f"Page {n}")
        pdf.drawString(30, 310, "125.00" if n == 2 else "120.00")
        if n != 9:
            left = 25 if n == 5 else 20
            color = [1, 0.5, 0] if n == 4 else [1, 1, 0]
            pdf.highlightAnnotation("private", Rect=(left, 300, 110, 330), Color=color)
        if n == 6:
            pdf.linkURL("https://example.invalid/", (30, 340, 150, 360))
        if n in (7, 8):
            pdf.highlightAnnotation("second", Rect=(120, 300, 180, 330))
        pdf.showPage()
    pdf.save()
    # 模拟带可见外观和 /FT 的非标准签名字段，不加入真实签名值。
    before = b"/Contents (private)"
    return stream.getvalue().replace(before, b"/FT /Sig".ljust(len(before)))


def _shared_stamp_pdf(flags=4, *, scan=None):
    stream = io.BytesIO()
    pdf = Canvas(stream, pagesize=(300, 400))
    pdf.beginForm("demo", 0, 0, 80, 30)
    pdf.setFillColorRGB(1, 0, 0)
    pdf.rect(0, 0, 80, 30, fill=1, stroke=0)
    pdf.endForm()
    appearance = PDFDictionary({"N": PDFObjectReference(pdf._doc.getXObjectName("demo"))})
    for number in (1, 2, 3):
        if scan is None:
            pdf.drawString(30, 310, "120,000.00")
        else:
            pdf.drawImage(ImageReader(scan), 0, 0, 300, 400)
        if number == 1:
            stamp = PDFDictionary(
                {
                    "Type": PDFName("Annot"),
                    "Subtype": PDFName("Stamp"),
                    "F": flags,
                    "Rect": PDFArray([20, 300, 100, 330]),
                    "AP": appearance,
                }
            )
            pdf._addAnnotation(stamp, name="shared")
        if number == 2:
            pdf._annotatePage("shared")
        pdf.highlightAnnotation("note", Rect=(150, 300, 190, 330), Color=[1, 1, 0])
        pdf.showPage()
    pdf.save()
    return stream.getvalue()


def test_ocr_copy_preserves_original_and_non_seal_annotations(tmp_path):
    path = tmp_path / "original.pdf"
    original = _shared_stamp_pdf()
    path.write_bytes(original)
    assert mineru._ocr_input(path, [3], tmp_path, lambda: None) == (path, {})
    copy, hidden = mineru._ocr_input(path, [1, 2, 3], tmp_path, lambda: None)
    assert copy != path and hidden == {1: [0], 2: [0]}
    with PdfAdapter(path) as source, PdfAdapter(copy) as ocr:
        for n in (1, 2, 3):
            report, image = source.inspect_for_mineru(n)
            updated, cleaned = ocr.inspect_for_mineru(n)
            assert report.native_text == updated.native_text == "120,000.00"
            assert report.annotations == updated.annotations
            assert updated.annotation_pixels_changed  # 同页普通高亮仍在
            assert np.array_equal(image, cleaned) == (n == 3)
            assert np.array_equal(image[:, 250:], cleaned[:, 250:])
        with pytest.raises(FileExistsError):
            ocr.save_ocr_copy(path)
    assert path.read_bytes() == original


@pytest.mark.parametrize("flags", [2, 32])  # Hidden、NoView
def test_ocr_copy_ignores_previously_hidden_stamps(tmp_path, flags):
    path = tmp_path / "original.pdf"
    path.write_bytes(_shared_stamp_pdf(flags))
    assert mineru._ocr_input(path, [1, 2], tmp_path, lambda: None) == (path, {})
    assert list(tmp_path.iterdir()) == [path]


def test_ocr_copy_failure_keeps_input_and_cleans_up(tmp_path, monkeypatch):
    path = tmp_path / "original.pdf"
    original = _shared_stamp_pdf()
    path.write_bytes(original)
    monkeypatch.setattr("backend.adapters.pdf_adapter.pdfium_c.FPDFAnnot_SetFlags", lambda *_: 0)
    with pytest.raises(mineru.MineruParseError, match="无法生成签章识别副本"):
        mineru.parse_document(
            pdf=path,
            frames={},
            pages=[1],
            tier="basic",
            directory=tmp_path,
            check_active=lambda: None,
        )
    assert list(tmp_path.iterdir()) == [path] and path.read_bytes() == original


def test_ocr_copy_rejects_missing_seals_before_inference(tmp_path, monkeypatch):
    path = tmp_path / "original.pdf"
    original = _shared_stamp_pdf()
    path.write_bytes(original)

    # 页数仍然相符，原序号却已变成普通批注。仅检查看不见签章会漏掉这种错误。
    def save_wrong_copy(self, target):
        target.write_bytes(original.replace(b"/Stamp", b"/Text "))

    monkeypatch.setattr(PdfAdapter, "save_ocr_copy", save_wrong_copy)
    with pytest.raises(mineru.MineruParseError, match="签章识别副本校验失败"):
        mineru.parse_document(
            pdf=path,
            frames={},
            pages=[1, 2],
            tier="basic",
            directory=tmp_path,
            check_active=lambda: None,
        )
    assert list(tmp_path.iterdir()) == [path] and path.read_bytes() == original


@pytest.mark.parametrize("visual", [False, True])
def test_ocr_view_is_separate_from_frozen_original(project, sdk, monkeypatch, visual):
    def parse(**kw):
        sdk.append(kw["pages"])
        return mineru.MineruParseResult(
            pages=[
                dict(_page(1, _block(TEXT)), ocr_hidden_annotations=[0]),
                _page(2, _block(TEXT), _block("印章 999元", "image_body", 1, sub_type="seal")),
            ],
            runtime={},
        )

    monkeypatch.setattr(mineru, "parse_document", parse)
    client, _ = project
    body = _similarity(project, _repeated_annotations(), pages="1-2")
    body["required_channels"] = ["text", "critical_fields"] + (["visual"] if visual else [])
    for _ in range(2):
        base, summary, pair, evidence = _run(project, body)
        assert not summary["fully_checked_units"]
        assert "999" not in json.dumps([e["old"] for e in evidence], ensure_ascii=False)
        units = f"{base}/inputs/{pair['input_a_id']}/units"
        url = f"{units}/1/preview"
        original = client.get(url).json()
        ocr = client.get(url + "?view=ocr").json()
        assert original["view"] == "original" and ocr["view"] == "ocr"
        assert original["ocr_hidden_seals"] == ocr["ocr_hidden_seals"] == 1
        assert original["image_data_uri"] != ocr["image_data_uri"]
        assert original["text"] == ocr["text"] == TEXT
        assert client.get(url).json() == original
        sizes = []
        for result in (original, ocr):
            png = base64.b64decode(result["image_data_uri"].split(",")[1])
            with Image.open(io.BytesIO(png)) as image:
                sizes.append(image.size)
        assert sizes[0] == sizes[1]
        other = client.get(f"{units}/2/preview").json()
        assert other["text"] == TEXT and other["seal_blocks"][0]["text"] == "印章 999元"
        assert client.get(f"{units}/2/preview?view=ocr").status_code == 422
        assert client.get(f"{units}/3/preview?view=ocr").status_code == 404
        assert client.get(url + "?view=invalid").status_code == 422
    assert sdk == [[1, 2]]
    monkeypatch.setattr(PdfAdapter, "seal_annotations", lambda *args: [])
    assert client.get(url + "?view=ocr").status_code == 409


def test_seal_text_never_counts_as_body_fields_or_coverage():
    seal = _block("印章金额 999元", "image_body", 1, sub_type="seal")
    unit = _page(1, _block("金额 120元"), seal)
    assert mineru.physical_text(unit) == "金额 120元"
    report = SimpleNamespace(
        native_text="金额 120元 本段缺失",
        annot_count=0,
        invisible_text_objects=0,
        garbled_char_count=0,
        regions_needing_ocr=[],
    )
    assert mineru.coverage_gaps(unit["blocks"], None, report) == [
        "MINERU_SEAL_OVERLAP_REVIEW",
        "MINERU_TEXT_COVERAGE_REVIEW",
    ]
    seal["bbox"] = [0.1, 0.3, 0.9, 0.6]
    assert mineru.coverage_gaps(unit["blocks"], None, report) == ["MINERU_TEXT_COVERAGE_REVIEW"]
    pages = [unit, _page(2, seal), _page(3, _block("下一页", join=_join([1, 0])))]
    doc, uncertain = mineru.build_document(pages, separate_hf=False, is_pdf=True)
    assert doc.body_text == "金额 120元\n下一页" and uncertain == {3}
    assert doc.barriers and [r[0] for r in doc.regions] == [1, 3]
    assert [f.raw_text for f in extract_critical_fields(doc.body_text)] == ["120元"]
    assert mineru.coverage_gaps([seal], None) == ["MINERU_SEAL_ONLY"]


def test_annotation_groups_survive_cache_without_collapsing_gaps(project, sdk):
    client, _ = project
    body = _similarity(project, _repeated_annotations(), pages="1-9")
    for _ in range(2):
        base, summary, pair, _ = _run(project, body)
        assert len(pair["gaps"]) == len(summary["gaps"])
        assert all(g in pair["gaps"] for g in summary["gaps"])
        assert summary["selected_units"] == 18 and summary["fully_checked_units"] == 2
        assert len(summary["gaps"]) == 20
        for source in (pair["input_a_id"], pair["input_b_id"]):
            gaps = [g for g in pair["gaps"] if g["input_id"] == source]
            signatures = [g for g in gaps if g["reason"] == "MINERU_PDF_SIGNATURE_REVIEW"]
            assert [g["page"] for g in signatures] == list(range(1, 9))
            layouts = [g.get("annotation_layout_page") for g in signatures]
            matches = [g.get("annotation_match_page") for g in signatures]
            assert layouts == [1, 1, 1, 1, None, None, 7, 7]
            assert matches == [1, None, 1, None, None, None, 7, 7]
            other = [g for g in gaps if g["reason"] == "MINERU_PDF_ANNOTATION_REVIEW"]
            assert [(g["page"], g["annotation_match_page"]) for g in other] == [(7, 7), (8, 7)]
            url = f"{base}/inputs/{source}/units/8/preview"
            preview = client.get(url).json()
            assert [a["kind"] for a in preview["pdf_annotations"]] == ["signature", "annotation"]
            assert preview["image_data_uri"] and preview["text"] == TEXT
            assert "annotation_review_keys" not in preview
        for metadata in (True, False):
            result = client.post(
                base + "/exports", json={"format": "json", "reveal_metadata": metadata}
            )
            exported = client.get(result.json()["download_url"]).json()
            assert len(exported["gaps"]) == 20
            assert "annotation_review_keys" not in json.dumps(exported)
            if metadata:
                assert exported["gaps"] == summary["gaps"]
            else:
                assert "annotation_layout_page" not in json.dumps(exported)
                assert "annotation_match_page" not in json.dumps(exported)
    assert sdk == [("flash", list(range(1, 10)), [])]

    # 相同输入但选页不同，不能引入范围外的代表页或其他输入的组。
    body["inputs"][0]["scope"] = {"pages": "3,4,8"}
    _, summary, _, _ = _run(project, body)
    full_id = next(g["input_id"] for g in summary["gaps"] if g["page"] == 1)
    first = [g for g in summary["gaps"] if g["input_id"] != full_id]
    assert {g["page"] for g in first} == {3, 4, 8}
    assert all("annotation_match_page" not in g for g in first)
    assert [g.get("annotation_layout_page") for g in first] == [3, 3, None, None]


def test_annotation_groups_require_complete_appearance_and_underlying_pixels(tmp_path, monkeypatch):
    path = tmp_path / "repeated.pdf"
    path.write_bytes(_repeated_annotations())
    with PdfAdapter(path) as pdf:
        report, image = pdf.inspect_for_mineru(7)
        plain = pdf.render_page(7, draw_annots=False).image_rgb
    layout, match = report.annotation_review_keys
    report.annotations.reverse()
    assert _annotation_review_keys(report, image, plain) == (layout, match)
    changed = plain.copy()
    changed[170, 85, 0] ^= 1
    other = _annotation_review_keys(report, image, changed)
    assert other[0] == layout and other[1] != match
    changed[0, 0, 0] ^= 1
    assert _annotation_review_keys(report, image, changed) is None
    assert _annotation_review_keys(report, image, image) is None
    first = report.annotations[0]
    report.annotations[0] = PdfAnnotation("signature", first.bbox)
    multiple = _annotation_review_keys(report, image, plain)
    assert multiple and multiple[0] != layout
    with monkeypatch.context() as patch:
        patch.setattr("backend.adapters.pdf_adapter._ANNOTATION_PIXEL_LIMIT", 10)
        assert _annotation_review_keys(report, image, plain) is None
    for item in (
        PdfAnnotation("stamp", None),
        PdfAnnotation("form", first.bbox),
        PdfAnnotation("unknown", first.bbox),
    ):
        report.annotations[0] = item
        assert _annotation_review_keys(report, image, plain) is None
    report.annotations[0] = PdfAnnotation("stamp", first.bbox)
    assert _annotation_review_keys(report, image, plain)[0] != layout
    report.annot_count += 1
    assert _annotation_review_keys(report, image, plain) is None


def test_failed_annotation_grouping_preserves_visibility(tmp_path, monkeypatch):
    path = tmp_path / "review.pdf"
    path.write_bytes(_repeated_annotations())

    def unavailable(*args):
        raise MemoryError

    monkeypatch.setattr("backend.adapters.pdf_adapter._annotation_review_keys", unavailable)
    with PdfAdapter(path) as pdf:
        report, pixels = pdf.inspect_for_mineru(1)
        assert report.annotation_pixels_changed and report.annotation_review_keys is None
        assert mineru.coverage_gaps([_block(TEXT)], pixels, report) == [
            "MINERU_PDF_SIGNATURE_REVIEW"
        ]


@pytest.mark.parametrize("failure", ["pixel", "render", "memory", "missing"])
def test_link_review_requires_complete_pixel_check(tmp_path, monkeypatch, failure):
    path = tmp_path / "links.pdf"
    path.write_bytes(_annotated_pdf())
    with PdfAdapter(path) as pdf:
        report, _ = pdf._audit_page(1)
        assert mineru.coverage_gap([_block(TEXT)], None, report) == "MINERU_PDF_ANNOTATION_REVIEW"
        original = pdf.render_page

        def render(number, *, draw_annots=True):
            result = original(number, draw_annots=draw_annots)
            if not draw_annots:
                if failure == "render":
                    raise RuntimeError("无法生成对照图")
                if failure == "memory":
                    raise MemoryError
                result.image_rgb = result.image_rgb.copy()
                result.image_rgb[0, 0, 0] ^= 1
            return result

        monkeypatch.setattr(pdf, "render_page", render)
        if failure == "missing":
            monkeypatch.setattr(
                "backend.adapters.pdf_adapter.pdfium_c.FPDFPage_GetAnnot", lambda *args: None
            )
        report, pixels = pdf.inspect_for_mineru(1, visual_required=True)
        assert report.annotation_review_keys is None
        assert pixels[0, 0, 0] == 255 and report.annotation_pixels_changed is not False
        expected = (
            "MINERU_PDF_ANNOTATION_REVIEW" if failure == "missing" else "MINERU_PDF_LINK_REVIEW"
        )
        assert mineru.coverage_gaps([_block(TEXT)], pixels, report) == [expected]


@pytest.mark.parametrize("angle", [0, 90, 180, 270])
def test_pdf_highlight_matches_rendered_pixels_after_crop_and_rotation(tmp_path, angle):
    path = tmp_path / "highlight.pdf"
    pdf = Canvas(str(path), pagesize=(300, 400))
    pdf.setPageRotation(angle)
    pdf.setCropBox((-100, 10, 275, 420))
    pdf.highlightAnnotation("sample", Rect=(38, 78, 162, 101))
    pdf.showPage()
    pdf.save()
    with PdfAdapter(path) as adapter:
        report, image = adapter.inspect_for_mineru(1)
        plain = adapter.render_page(1, draw_annots=False)
        assert report.annotation_pixels_changed is True
        assert report.annotation_review_keys is not None
        assert plain.transforms.display_width == report.display_width
        assert plain.transforms.display_height == report.display_height
        y, x = np.nonzero(np.any(image != plain.image_rgb, axis=-1))
        h, w = image.shape[:2]
        left, top, right, bottom = report.annotations[0].bbox
        assert [left * w, top * h, right * w, bottom * h] == pytest.approx(
            [x.min(), y.min(), x.max() + 1, y.max() + 1], abs=1
        )


@pytest.mark.parametrize(
    "rect,expected",
    [
        (b"150 320 30 300", (0.1, 0.2, 0.5, 0.25)),
        (b"-10 300 30 420", (0.0, 0.0, 0.1, 0.25)),
        (b"310 20 350 100", None),
    ],
)
def test_link_rectangle_clipped_to_original_page(tmp_path, rect, expected):
    path = tmp_path / "clipped.pdf"
    path.write_bytes(_annotated_pdf().replace(b"30 300 150 320", rect))
    with PdfAdapter(path) as adapter:
        report, pixels = adapter.inspect_for_mineru(1)
        assert report.annotations == [PdfAnnotation("link", expected)]
        assert mineru.coverage_gaps([_block(TEXT)], pixels, report) == (
            [] if expected else ["MINERU_PDF_LINK_REVIEW"]
        )


@pytest.mark.parametrize("style", [b"", b"/BS <</W 2>>", b"/Border [0 0 0] /BS <</W 2>>"])
def test_link_needs_explicit_zero_border_even_with_identical_pixels(tmp_path, style):
    path = tmp_path / "styled.pdf"
    # 用等长替换保留原 PDF 的交叉引用表。
    data = _annotated_pdf()
    before = b"/Border [ 0 0 0 ] /Rect [ 30 300 150 320 ] /Subtype /Link /Type /Annot"
    after = style + b" /Rect [30 300 150 320]/Subtype/Link"
    assert before in data and len(after) <= len(before)
    path.write_bytes(data.replace(before, after.ljust(len(before))))
    with PdfAdapter(path) as adapter:
        report, pixels = adapter.inspect_for_mineru(1)
        assert report.annotation_pixels_changed is False
        assert mineru.coverage_gaps([_block(TEXT)], pixels, report) == ["MINERU_PDF_LINK_REVIEW"]
        mixed, pixels = adapter.inspect_for_mineru(2)
        assert mineru.coverage_gaps([_block(TEXT)], pixels, mixed) == [
            "MINERU_PDF_ANNOTATION_REVIEW",
            "MINERU_PDF_LINK_REVIEW",
        ]


def test_large_electronic_page_skips_extra_annotation_render(tmp_path, monkeypatch):
    path = tmp_path / "large.pdf"
    pdf = Canvas(str(path), pagesize=(5000, 5000))
    pdf.drawString(50, 100, "Synthetic contract")
    pdf.linkURL("https://example.invalid/", (50, 100, 150, 120), thickness=0)
    pdf.showPage()
    pdf.save()
    with PdfAdapter(path) as adapter:
        monkeypatch.setattr(adapter, "render_page", lambda *_a, **_kw: pytest.fail("超出像素配额"))
        report, pixels = adapter.inspect_for_mineru(1)
        assert pixels is None and report.annotation_pixels_changed is None
        assert report.annotation_review_keys is None
        assert mineru.coverage_gaps([_block(TEXT)], pixels, report) == ["MINERU_PDF_LINK_REVIEW"]


def test_signature_stamp_form_and_text_layer_gaps_are_independent(tmp_path):
    path = tmp_path / "signature.pdf"
    # 等长替换生成自定义批注，保持 PDF 交叉引用偏移不变。
    data = _annotated_pdf()
    before = b"/Contents (private note)"
    path.write_bytes(data.replace(before, b"/FT /Sig".ljust(len(before))))
    with PdfAdapter(path) as pdf:
        report, pixels = pdf.inspect_for_mineru(2)
        assert [a.kind for a in report.annotations] == ["link", "signature"]
        assert mineru.coverage_gaps([_block(TEXT)], pixels, report) == [
            "MINERU_PDF_SIGNATURE_REVIEW"
        ]
        report.annotations.extend(PdfAnnotation(kind, None) for kind in ("stamp", "form", "form"))
        report.annot_count = len(report.annotations)
        report.invisible_text_objects = report.garbled_char_count = 1
        assert mineru.coverage_gaps([_block(TEXT)], pixels, report) == [
            "MINERU_PDF_SIGNATURE_REVIEW",
            "MINERU_PDF_STAMP_REVIEW",
            "MINERU_PDF_FORM_REVIEW",
            "MINERU_PDF_INVISIBLE_TEXT_REVIEW",
            "MINERU_PDF_GARBLED_TEXT_REVIEW",
        ]


def test_frame_scope_and_tiff_cache(project, sdk):
    buf = io.BytesIO()
    images = [Image.new("RGB", (180, 200), c) for c in ("red", "green", "blue")]
    images[0].save(buf, format="TIFF", save_all=True, append_images=images[1:])
    body = _similarity(project, buf.getvalue(), "2-3", "tiff")
    for _ in range(2):
        _, summary, _, ev = _run(project, body)
        assert summary["fully_checked_units"] == 4 and ev
        assert {a["unit_index"] for e in ev for a in e["anchors"]} == {2, 3}
        assert all(len(e["anchors"]) == 2 for e in ev)
    assert sdk == [("flash", [2, 3], [2, 3])]


def test_stitched_fields_and_header_provenance():
    def doc(score, header, page_no):
        units = [
            _page(
                4,
                _block(header, "header"),
                _block("📌本项目本项最高得", index=1),
                _block(page_no, "page_number", 2),
            ),
            _page(
                5,
                _block(score + "分，按实际细则计分。", continues_prev=True, join=_join([4, 1])),
                _block("7", index=1),
            ),
        ]
        result, uncertain = mineru.build_document(units, separate_hf=True, is_pdf=True)
        assert not uncertain and len(result.paragraphs) == 2
        assert result.body_text.endswith("\n7") and header not in result.body_text
        return result

    a, b = doc("19", "甲标书", "4"), doc("1 8.7", "乙标书", "5")
    diff = diff_stitched_documents(a, b)
    (field,) = [e for e in diff.evidence if e.channel == "critical_fields"]
    assert (field.field_name, field.old_text, field.new_text) == ("score", "19", "1 8.7")
    for anchor, d, value in zip(field.anchors, (a, b), ("19", "1 8.7"), strict=True):
        assert anchor["unit_index"] == 5 and anchor["granularity"] == "region"
        assert anchor["polygon"][0] == [60, 160]
        assert d.body_text[anchor["char_start"] : anchor["char_end"]] == value
        assert anchor["utf16_start"] == anchor["char_start"] + 1
    (header,) = [e for e in diff.evidence if e.channel == "header_footer"]
    assert header.old_text == "甲标书" and header.new_text == "乙标书"
    assert [anc["unit_index"] for anc in header.anchors] == [4, 4]
    assert [anc["unit_index"] for anc in diff.evidence[0].anchors] == [4, 5, 4, 5]
    assert not any(f.field_type == "score" for f in extract_critical_fields("最高得1\t8.7分"))
    assert not diff_stitched_documents(a, doc("19", "甲标书", "9")).evidence


def test_mineru_diff_selected_channels(project, sdk, monkeypatch):
    pages = {}

    def upload(name, header, amount, role="target"):
        data = _pdf(name)
        pages[data] = _page(
            1, _block(header, "header"), _block(f"合同总金额为{amount}元。", index=1)
        )
        return _file(project, data, f"{name}.pdf", role)

    def parse(**kw):
        return mineru.MineruParseResult(pages=[pages[kw["pdf"].read_bytes()]], runtime={})

    monkeypatch.setattr(mineru, "parse_document", parse)
    left = upload("a", "第一章", 120000, "reference")
    both = upload("b", "第二章", 130000)
    body = upload("c", "第一章", 130000)
    header = upload("d", "第二章", 120000)

    for channel in ("text", "critical_fields", "header_footer"):
        request = _body([left, both], [channel], overrides=ENGINE)
        _, summary, pair, evidence = _run(project, request)
        assert summary["outcome"] == "CHANGES_FOUND"
        assert [e["channel"] for e in evidence] == [channel]
        assert evidence[0]["parent_evidence_id"] is None
        assert pair["metrics"]["unique_events"]["DIFF_MOD"] == 1
        other = body if channel == "header_footer" else header
        _, summary, pair, evidence = _run(project, dict(request, inputs=[left, other]))
        assert not evidence and not any(pair["metrics"]["unique_events"].values())
        assert summary["outcome"] == pair["outcome"] == "NO_CHANGE_FOUND"


def test_fields_only_keep_added_and_deleted_anchors():
    def doc(*blocks):
        return mineru.build_document([_page(1, *blocks)], separate_hf=True, is_pdf=True)[0]

    plain = doc(_block(TEXT))
    extra = doc(_block(TEXT), _block("预算金额为120000元。", index=1))
    for left, right, side, kind in (
        (plain, extra, "B", "DIFF_ADD"),
        (extra, plain, "A", "DIFF_DEL"),
    ):
        result = diff_stitched_documents(left, right, channels=["critical_fields"])
        (field,) = result.evidence
        assert field.field_name == "amount" and field.parent_evidence_id is None
        assert result.unique_event_counts[kind] == 1
        (anchor,) = field.anchors
        assert anchor["side"] == side and anchor["logical_path"] == "mineru/text/1"
        value = extra.body_text[anchor["char_start"] : anchor["char_end"]]
        assert value == (field.old_text or field.new_text) == "120000元"


def test_header_swaps_preserve_physical_sources():
    def doc(items, start=1):
        pages = [
            _page(i, _block(text, kind), _block(TEXT, index=1))
            for i, (kind, text) in enumerate(items, start)
        ]
        return mineru.build_document(pages, separate_hf=True, is_pdf=True)[0]

    items = [("header", "第一章"), ("header", "第二章")]
    left = doc(items)
    (moved,) = diff_stitched_documents(left, doc(items[::-1])).evidence
    assert moved.channel == "header_footer"
    assert [a["unit_index"] for a in moved.anchors] == [1, 2, 1, 2]
    (swapped,) = diff_stitched_documents(left, doc([items[0], ("footer", "第二章")])).evidence
    assert [a["unit_index"] for a in swapped.anchors] == [2, 2]
    assert [a["logical_path"] for a in swapped.anchors] == ["mineru/header/0", "mineru/footer/0"]
    assert not diff_stitched_documents(left, doc(items, start=5)).evidence


def test_same_page_repeated_headers_keep_unmatched_occurrence():
    def doc(repeat):
        items = [_block("相同标题", "header", i) for i in range(repeat)]
        items += [_block(str(i), "page_number", i + 5) for i in range(repeat)]
        return mineru.build_document([_page(1, *items)], separate_hf=True, is_pdf=True)[0]

    (change,) = diff_stitched_documents(doc(2), doc(1)).evidence
    assert change.evidence_type == "DIFF_DEL" and change.old_text == "相同标题"
    assert [a["logical_path"] for a in change.anchors] == ["mineru/header/1"]


@pytest.mark.parametrize("pdf,second,blank", [(True, 3, False), (True, 3, True), (False, 2, False)])
def test_disjoint_pages_cannot_form_fields_or_templates(pdf, second, blank):
    units = [_page(1, _block("最高得1"))]
    if blank:
        units.append(_page(2))
    units.append(_page(second, _block("8.7分，预算100元", continues_prev=True, join=_join([1, 0]))))
    doc, uncertain = mineru.build_document(units, separate_hf=True, is_pdf=pdf)
    assert uncertain == {second} and doc.barriers == [(4, 5)]
    extracted = runner.ExtractedInputDoc("id", None, "target", "sample", "pdf", 2, 0, doc)
    assert not any(f.field_type == "score" for f in extracted.critical_fields)
    for f in extracted.critical_fields:
        assert doc.body_text[f.char_start : f.char_end] == f.raw_text
    (pair,) = run_similarity_analysis(
        [SimilarityDocInput(i, doc.body_text, barriers=doc.barriers) for i in ("a", "b")],
        exclude_phrases=[doc.body_text],
    ).pairs
    assert not pair.template_excluded_a and not pair.template_excluded_b


def test_template_colon_width_preserves_offsets_and_numbers():
    assert find_template_excluded_intervals("前甲:\n乙10元后", exclude_phrases=["甲：乙10元"]) == [
        (1, 8)
    ]
    for phrase in ("甲乙10元", "甲：乙11元", "甲；乙10元"):
        assert not find_template_excluded_intervals("甲:乙10元", exclude_phrases=[phrase])


def test_region_gaps_and_table_boundaries():
    blank = np.full((50, 50, 3), 255, dtype=np.uint8)
    assert mineru.coverage_gap([], blank) is None
    assert mineru.coverage_gaps(
        [
            _block("", "table_body", table_grid_review=True),
            _block("", "image_body", sub_type="seal"),
        ],
        None,
    ) == ["MINERU_UNREADABLE_TABLE", "MINERU_TABLE_GRID_REVIEW", "MINERU_SEAL_REVIEW"]
    assert (
        mineru.coverage_gap([_block("章", "image_body", sub_type="seal")], blank)
        == "MINERU_SEAL_ONLY"
    )
    assert (
        mineru.coverage_gap([_block(TEXT), _block("", "table_body")], blank)
        == "MINERU_UNREADABLE_TABLE"
    )
    report = SimpleNamespace(
        native_text=TEXT,
        annot_count=0,
        invisible_text_objects=0,
        garbled_char_count=0,
        regions_needing_ocr=[
            SimpleNamespace(kind="image_needs_ocr", bbox_display=(20, 60, 80, 90))
        ],
        display_width=100,
        display_height=100,
    )
    assert mineru.coverage_gap([_block(TEXT)], None, report) == "MINERU_UNMAPPED_IMAGE"
    report.regions_needing_ocr = []
    assert mineru.coverage_gap([_block("正文")], None, report) == "MINERU_TEXT_COVERAGE_REVIEW"
    pages = [
        _page(39, _block("第一行", "table_body", logical_html="<table/>")),
        _page(40, _block("第二行", "table_body", continues_prev=True, table_prev=[39, 0])),
    ]
    doc, uncertain = mineru.build_document(pages, separate_hf=True, is_pdf=True)
    assert not uncertain and [p[0] for p in doc.page_spans] == [39, 40]
    assert mineru.build_document(pages[1:], separate_hf=True, is_pdf=True)[1] == {40}


def _table_page(number, values, **extra):
    text = "\t".join(values)
    cells = []
    start = 0
    for i, value in enumerate(values, 1):
        cells.append(
            {
                "start": start,
                "end": start + len(value),
                "row": 1,
                "column": i,
                "rowspan": 1,
                "colspan": 1,
            }
        )
        start += len(value) + 1
    return _page(number, _block(text, "table_body", table_cells=cells, **extra))


def _paginated_table(rows, cuts, first=1):
    """按指定断行位置提供已经由解析器核对过的原页与整表坐标。"""
    pages = []
    start = 0
    for page, stop in enumerate((*cuts, len(rows)), first):
        lines, cells = [], []
        offset = 0
        for row in range(start, stop):
            part = _table_page(page, rows[row])["blocks"][0]
            lines.append(part["text"])
            for cell in part["table_cells"]:
                cell.update(
                    row=row - start + 1, start=offset + cell["start"], end=offset + cell["end"]
                )
                if cuts:
                    cell.update(
                        logical_row=row + 1, logical_column=cell["column"], logical_colspan=1
                    )
                cells.append(cell)
            offset += len(part["text"]) + 1
        block = _block("\n".join(lines), "table_body", table_cells=cells)
        if start:
            block.update(continues_prev=True, table_prev=[page - 1, 0])
        elif cuts:
            block["logical_html"] = "<table/>"
        pages.append(_page(page, _block(str(page), "page_number", 1), block))
        start = stop
    return pages


@pytest.mark.parametrize("cuts", [(), (1,), (1, 3)])
def test_repaginated_table_preserves_physical_and_logical_locations(cuts):
    rows = [["📌项目", "金额", ""], ["甲", "100元", ""], ["", "230元", ""], ["乙", "310元", ""]]

    def doc(values, breaks):
        pages = _paginated_table(values, breaks)
        result, uncertain = mineru.build_document(pages, separate_hf=True, is_pdf=True)
        assert not uncertain
        return result

    left = doc(rows, (2,))
    original = (left.body_text, left.paragraphs.copy(), left.tables.copy())
    right = doc(rows, cuts)
    assert not diff_stitched_documents(left, right).evidence
    changed = doc([*rows[:2], ["", "999元", ""], rows[3]], cuts)
    result = diff_stitched_documents(left, changed)
    text, field = result.evidence
    assert text.evidence_type == "DIFF_MOD" and field.parent_evidence_id == text.evidence_id
    assert (field.old_text, field.new_text) == ("230元", "999元")
    for anchor, source, value, page, row in zip(
        field.anchors,
        (left, changed),
        ("230元", "999元"),
        (2, 2 if cuts else 1),
        (1, 2 if cuts else 3),
        strict=True,
    ):
        assert anchor["unit_index"] == page
        assert f"/cell/{row}/2/1/1" in anchor["logical_path"]
        assert ("/logical/3/2/1" in anchor["logical_path"]) == (source is left or bool(cuts))
        assert source.body_text[anchor["char_start"] : anchor["char_end"]] == value
        assert anchor["utf16_start"] == anchor["char_start"] + 1
    (reverse,) = diff_stitched_documents(changed, left, channels=["critical_fields"]).evidence
    assert (reverse.old_text, reverse.new_text) == ("999元", "230元")
    assert reverse.parent_evidence_id is None
    assert original == (left.body_text, left.paragraphs, left.tables)


@pytest.mark.parametrize("labels", [("技术", "报价"), ("技术", "技术"), ("1", "2")])
def test_repaginated_table_modified_first_row_requires_distinct_labels(labels):
    def doc(amount, cuts):
        rows = [["履约", amount], [labels[0], "110元"], [labels[1], "120元"]]
        pages = _paginated_table(rows, cuts)
        return mineru.build_document(pages, separate_hf=True, is_pdf=True)[0]

    left, right = doc("900元", (1,)), doc("100元", ())
    old, new = align_table_breaks(left, right)
    if labels != ("技术", "报价"):
        assert old.paragraphs == left.paragraphs and new.paragraphs == right.paragraphs
        return
    assert old.keys == new.keys
    (change,) = diff_stitched_documents(left, right, channels=["critical_fields"]).evidence
    assert (change.old_text, change.new_text) == ("900元", "100元")
    assert change.anchors[0]["logical_path"].endswith("/logical/1/2/1")
    assert change.anchors[1]["logical_path"].endswith("/cell/1/2/1/1")


def test_repaginated_table_all_breaks_preserve_short_amount_changes():
    """单独占一页的短金额也须按整表坐标配对，避免退回文本相似度。"""
    from itertools import combinations, product

    def doc(cuts, amount):
        rows = [
            ["📌费用", "金额", ""],
            ["交付项", "100元", ""],
            ["交付项", "100元", ""],
            ["", amount, ""],
            ["核查项", "100元", ""],
        ]
        pages = _paginated_table(rows, cuts, first=4)
        return mineru.build_document(pages, separate_hf=True, is_pdf=True)[0]

    breaks = [cuts for size in range(5) for cuts in combinations(range(1, 5), size)]
    docs = {cuts: (doc(cuts, "100元"), doc(cuts, "999元")) for cuts in breaks}
    for a, b in product(breaks, repeat=2):
        left = docs[a][0]
        unchanged, right = docs[b]
        assert not diff_stitched_documents(left, unchanged).evidence
        (change,) = diff_stitched_documents(left, right, channels=["critical_fields"]).evidence
        assert (change.old_text, change.new_text) == ("100元", "999元")
        for anchor, source, cuts, value in zip(
            change.anchors, (left, right), (a, b), ("100元", "999元"), strict=True
        ):
            assert source.body_text[anchor["char_start"] : anchor["char_end"]] == value
            assert anchor["unit_index"] == 4 + sum(i <= 3 for i in cuts)
            assert anchor["utf16_start"] == anchor["char_start"] + 1


@pytest.mark.parametrize("cuts", [((3,), (2, 4)), ((2,), ()), ((), (3,)), ((), ())])
@pytest.mark.parametrize("remove_last", [False, True])
def test_table_row_edits_preserve_amounts_and_positions(cuts, remove_last):
    rows = [
        ["📌项目", "金额", ""],
        ["窗帘", "500元", ""],
        ["灯具", "600元", ""],
        ["柜台", "700元", ""],
        ["管线", "800元", ""],
    ]
    changed = [*rows[:2], ["桌椅", "900元", ""], rows[2], ["柜台", "750元", ""]]
    if not remove_last:
        changed.append(rows[-1])

    def doc(values, breaks):
        pages = _paginated_table(values, breaks, first=5)
        return mineru.build_document(pages, separate_hf=True, is_pdf=True)[0]

    left, right = doc(rows, cuts[0]), doc(changed, cuts[1])
    result = diff_stitched_documents(left, right)
    events = {e.evidence_id: e for e in result.evidence if e.channel == "text"}
    fields = [e for e in result.evidence if e.channel == "critical_fields"]
    expected = {("700元", "750元"): "DIFF_MOD", (None, "900元"): "DIFF_ADD"}
    if remove_last:
        expected["800元", None] = "DIFF_DEL"
    assert len(events) == len(fields) == len(expected)
    for change in fields:
        parent = events[change.parent_evidence_id]
        assert parent.event_id == change.event_id
        assert parent.evidence_type == expected.pop((change.old_text, change.new_text))
        assert len(change.anchors) == (2 if parent.evidence_type == "DIFF_MOD" else 1)
        for anchor in change.anchors:
            if anchor["side"] == "A":
                source, values, breaks, value = left, rows, cuts[0], change.old_text
            else:
                source, values, breaks, value = right, changed, cuts[1], change.new_text
            row = next(i for i, r in enumerate(values, 1) if r[1] == value)
            before = [cut for cut in breaks if cut < row]
            assert anchor["unit_index"] == 5 + len(before)
            path = f"/cell/{row - max(before, default=0)}/2/1/1"
            if breaks:
                path += f"/logical/{row}/2/1"
            assert anchor["logical_path"].endswith(path)
            assert source.body_text[anchor["char_start"] : anchor["char_end"]] == value
            assert anchor["utf16_start"] == anchor["char_start"] + 1
            assert anchor["utf16_end"] == anchor["char_end"] + 1

    reverse = diff_stitched_documents(right, left, channels=["critical_fields"]).evidence
    assert len(reverse) == len(fields)
    assert all(e.parent_evidence_id is None for e in reverse)
    assert {(e.old_text, e.new_text) for e in reverse} == {(e.new_text, e.old_text) for e in fields}


def test_table_row_edits_do_not_turn_similar_rows_into_moves():
    rows = [
        ["项目", "金额"],
        ["配套安装调试服务第一批次", "12000元"],
        ["配套安装调试服务第二批次", "12000元"],
        ["配套安装调试服务第三批次", "12000元"],
    ]
    new = [rows[0], *rows[2:], ["配套安装调试服务第四批次", "12000元"]]
    left = mineru.build_document(_paginated_table(rows, (2,)), separate_hf=True, is_pdf=True)[0]
    right = mineru.build_document(_paginated_table(new, (1,)), separate_hf=True, is_pdf=True)[0]
    events = diff_stitched_documents(left, right).evidence
    assert [(e.evidence_type, e.old_text, e.new_text) for e in events if e.channel == "text"] == [
        ("DIFF_DEL", "\t".join(rows[1]), None),
        ("DIFF_ADD", None, "\t".join(new[-1])),
    ]


@pytest.mark.parametrize(
    "problem",
    [
        "duplicate_label", "reordered", "renamed", "one_common", "empty", "numbers",
        "amounts", "dates", "same_header", "merged", "review", "different_columns",
    ],
)
def test_table_row_edits_require_unique_consistent_sources(problem):
    rows = [["项目", "金额"], ["甲", "100元"], ["乙", "120元"], ["丙", "150元"]]
    new = [*rows[:2], ["丁", "200元"], *rows[2:]]
    if problem == "duplicate_label":
        new[2][0] = "甲"
    elif problem == "reordered":
        new[-1], new[-2] = new[-2], new[-1]
    elif problem == "renamed":
        new[-1] = ["戊", "150元"]
    elif problem == "one_common":
        rows = rows[:2]
    elif problem == "empty":
        new[2][0] = ""
    elif problem in {"numbers", "amounts", "dates"}:
        template = {"numbers": "{}", "amounts": "{}元", "dates": "2026年1月{}日"}[problem]
        for i, row in enumerate(new[1:], 1):
            row[0] = template.format(i)
    elif problem == "different_columns":
        new = [[*row, "备注"] for row in new]
    old_pages = _paginated_table(rows, (1,))
    pages = _paginated_table(new, (2,))
    if problem == "same_header":
        old_pages.extend(_paginated_table(rows[:2], (), first=3))
    elif problem == "merged":
        tail = pages[-1]["blocks"][-1]["table_cells"]
        tail[0].update(rowspan=2)
        del tail[2]
    elif problem == "review":
        pages[-1]["blocks"][-1]["table_grid_review"] = True
    left = mineru.build_document(old_pages, separate_hf=True, is_pdf=True)[0]
    right = mineru.build_document(pages, separate_hf=True, is_pdf=True)[0]
    for a, b in ((left, right), (right, left)):
        old, new_view = align_table_breaks(a, b)
        assert old.paragraphs == a.paragraphs and new_view.paragraphs == b.paragraphs
        assert not old.one_sided and not new_view.one_sided


def test_table_row_edits_all_breaks_preserve_names_and_repeated_amounts():
    from dataclasses import asdict
    from itertools import combinations, product

    rows = [["📌项目", "金额"], ["甲", "100元"], ["乙", "100元"], ["丙", "100元"]]
    changed = [rows[0], ["甲", "999元"], ["丁", "100元"], *rows[2:]]

    def docs(values):
        result = []
        for size in range(len(values)):
            for cuts in combinations(range(1, len(values)), size):
                doc = mineru.build_document(
                    _paginated_table(values, cuts), separate_hf=True, is_pdf=True
                )[0]
                result.append((doc, cuts))
        return result

    for (left, old_cuts), (right, new_cuts) in product(docs(rows), docs(changed)):
        original = asdict(left), asdict(right)
        for a, b in ((left, right), (right, left)):
            fields = diff_stitched_documents(a, b, channels=["critical_fields"]).evidence
            assert len(fields) == 2
            assert {(e.old_text, e.new_text) for e in fields} == (
                {("100元", "999元"), (None, "100元")} if a is left
                else {("999元", "100元"), ("100元", None)}
            )
            for event in fields:
                assert event.parent_evidence_id is None
                for anchor in event.anchors:
                    source = a if anchor["side"] == "A" else b
                    cuts = old_cuts if source is left else new_cuts
                    row = 2 if len(event.anchors) == 2 else 3
                    assert anchor["unit_index"] == 1 + sum(c < row for c in cuts)
                    expected = event.old_text if anchor["side"] == "A" else event.new_text
                    assert source.body_text[anchor["char_start"] : anchor["char_end"]] == expected
        assert (asdict(left), asdict(right)) == original


def test_table_row_edits_keep_renumbering_and_each_column_change():
    rows = [
        ["序号", "项目", "数量", "金额"],
        ["1", "安装", "2", "100元"],
        ["2", "检测", "3", "200元"],
        ["3", "维保", "4", "300元"],
    ]
    new = [
        rows[0], rows[1], ["2", "调试", "1", "150元"],
        ["3", "检测", "6", "250元"], ["4", "维保", "4", "300元"],
    ]
    left = mineru.build_document(_paginated_table(rows, (2,)), separate_hf=True, is_pdf=True)[0]
    right = mineru.build_document(_paginated_table(new, (3,)), separate_hf=True, is_pdf=True)[0]
    result = diff_stitched_documents(left, right)
    (amount, added) = [e for e in result.evidence if e.channel == "critical_fields"]
    assert (amount.old_text, amount.new_text) == ("200元", "250元")
    assert (added.old_text, added.new_text) == (None, "150元")
    assert amount.anchors[0]["logical_path"].endswith("/cell/1/4/1/1/logical/3/4/1")
    assert amount.anchors[1]["logical_path"].endswith("/cell/1/4/1/1/logical/4/4/1")
    parent = next(e for e in result.evidence if e.evidence_id == amount.parent_evidence_id)
    assert (parent.old_text, parent.new_text) == (
        "2\t检测\t3\t200元", "3\t检测\t6\t250元"
    )
    assert result.unique_event_counts == {
        "DIFF_ADD": 1, "DIFF_DEL": 0, "DIFF_MOD": 2, "DIFF_MOVE": 0
    }


def test_table_row_edits_keep_tables_and_surrounding_paragraphs_separate():
    rows = [["服务", "金额"], ["安装", "100元"], ["检测", "200元"]]
    more = [*rows[:2], ["调试", "150元"], rows[-1]]

    def doc(first, second, note):
        pages = _paginated_table(first, (1,))
        pages.append(_page(3, _block(note)))
        pages.extend(_paginated_table([["服务", "补贴"], *second[1:]], (2,), first=4))
        return mineru.build_document(pages, separate_hf=True, is_pdf=True)[0]

    left = doc(rows, more, "合同履约期限为20日")
    right = doc(more, rows, "合同履约期限为25日")
    events = diff_stitched_documents(left, right, channels=["critical_fields"]).evidence
    assert [(e.old_text, e.new_text, [a["unit_index"] for a in e.anchors]) for e in events] == [
        ("20日", "25日", [3, 3]),
        ("150元", None, [5]),
        (None, "150元", [2]),
    ]


def test_repaginated_table_same_text_shifted_column():
    rows = [["项目", "单价", "总价"], ["甲", "", ""], ["", "120元", ""]]
    left = mineru.build_document(_paginated_table(rows, (2,)), separate_hf=True, is_pdf=True)[0]
    pages = _paginated_table([*rows[:2], ["", "", "120元"]], ())
    right = mineru.build_document(pages, separate_hf=True, is_pdf=True)[0]
    removed, added = diff_stitched_documents(left, right, channels=["critical_fields"]).evidence
    assert (removed.old_text, removed.new_text) == ("120元", None)
    assert (added.old_text, added.new_text) == (None, "120元")
    assert removed.anchors[0]["logical_path"].endswith("/logical/3/2/1")
    assert added.anchors[0]["logical_path"].endswith("/cell/3/3/1/1")


@pytest.mark.parametrize(
    "problem", ["duplicate", "interrupted", "gap", "missing_grid", "wrong_row"]
)
def test_repaginated_table_does_not_force_ambiguous_matches(problem):
    rows = [["项目", "金额"], ["甲", "100元"], ["乙", "120元"]]
    pages = _paginated_table(rows, (2,))
    tail = pages[1]["blocks"][-1]
    if problem == "duplicate":
        pages.extend(_paginated_table(rows, (), first=3))
    elif problem == "interrupted":
        pages[0]["blocks"].append(_block("表格之间的独立条款", index=2))
    elif problem == "gap":
        pages[1]["page"] = 3
    elif problem == "missing_grid":
        tail.pop("table_cells")
        tail["table_grid_review"] = True
    elif problem == "wrong_row":
        tail["table_cells"][0]["logical_row"] = 4
    left, review = mineru.build_document(pages, separate_hf=True, is_pdf=True)
    right, _ = mineru.build_document(_paginated_table(rows, ()), separate_hf=True, is_pdf=True)
    if problem == "gap":
        assert review == {3}
    old, new = align_table_breaks(left, right)
    assert old.paragraphs == left.paragraphs and new.paragraphs == right.paragraphs
    result = diff_stitched_documents(left, right)
    assert result.evidence
    assert any(
        a["side"] == "A" and a["unit_index"] == 1 for e in result.evidence for a in e.anchors
    )


def test_table_review_preserves_local_cells_without_repaginating_a_partial_table():
    rows = [["项目", "金额"], ["甲", "120元"]]
    pages = _paginated_table(rows, ())
    first = pages[0]["blocks"][-1]
    first.update(table_grid_review=True, logical_html="<table/>")
    pages.append(_page(2, _block("", "table_body", table_prev=[1, 0], table_grid_review=True)))
    left, _ = mineru.build_document(pages, separate_hf=True, is_pdf=True)
    right, _ = mineru.build_document(_paginated_table(rows, (1,)), separate_hf=True, is_pdf=True)
    assert left.tables[0][-1].address == "/cell/2/2/1/1"
    assert align_table_breaks(left, right)[0].keys == [left.body_text]

    # 同页其他段落的续文待核不应清空已经逐格回读的原页行列。
    pages[0]["blocks"].insert(0, _block("上页续文", index=2, continues_prev=True))
    left, uncertain = mineru.build_document(pages, separate_hf=True, is_pdf=True)
    assert uncertain == {1}
    assert left.tables[left.paragraphs[-1][1]][-1].address == "/cell/2/2/1/1"


def test_table_fields_do_not_slide_across_empty_columns():
    def doc(values):
        return mineru.build_document([_table_page(1, values)], separate_hf=True, is_pdf=True)[0]

    left = doc(["", "📌费用说明", "100元", "200元", ""])
    right = doc(["", "📌费用说明", "", "210元", ""])
    deleted, modified = diff_stitched_documents(left, right, channels=["critical_fields"]).evidence
    assert (deleted.old_text, deleted.new_text) == ("100元", None)
    assert deleted.anchors[0]["logical_path"].endswith("/cell/1/3/1/1")
    assert (modified.old_text, modified.new_text) == ("200元", "210元")
    for anchor, source, value in zip(
        modified.anchors, (left, right), ("200元", "210元"), strict=True
    ):
        assert anchor["logical_path"].endswith("/cell/1/4/1/1")
        assert anchor["granularity"] == "region" and anchor["polygon"]
        assert source.body_text[anchor["char_start"] : anchor["char_end"]] == value
        assert anchor["utf16_start"] == anchor["char_start"] + 1

    inserted = doc(["", "📌费用说明", "100元", "500元", "200元", ""])
    (field,) = diff_stitched_documents(left, inserted, channels=["critical_fields"]).evidence
    assert (field.old_text, field.new_text) == (None, "500元")
    assert field.anchors[0]["logical_path"].endswith("/cell/1/4/1/1")


def test_same_text_in_different_cells_keeps_both_original_positions():
    def doc(values):
        return mineru.build_document([_table_page(1, values)], separate_hf=True, is_pdf=True)[0]

    left, right = doc(["120元", ""]), doc(["", "120元"])
    assert left.body_text == right.body_text
    result = diff_stitched_documents(left, right, channels=["critical_fields"])
    removed, added = result.evidence
    assert result.unique_event_counts["DIFF_MOD"] == 1
    assert (removed.old_text, removed.new_text) == ("120元", None)
    assert (added.old_text, added.new_text) == (None, "120元")
    assert removed.anchors[0]["logical_path"].endswith("/cell/1/1/1/1")
    assert added.anchors[0]["logical_path"].endswith("/cell/1/2/1/1")
    assert not diff_stitched_documents(left, left).evidence
    assert not diff_stitched_documents(left, doc(["", "120元", ""])).evidence


def test_moved_table_preserves_field_changes_between_empty_columns():
    def doc(values, position):
        blocks = [_block("第一段" + TEXT), _block("第二段" + TEXT)]
        blocks.insert(position, _table_page(1, values)["blocks"][0])
        for index, block in enumerate(blocks):
            block["index"] = index
        return mineru.build_document([_page(1, *blocks)], separate_hf=True, is_pdf=True)[0]

    value = "合同约定的金额为12000元"
    left, right = doc([value, ""], 0), doc(["", value], 2)
    move, change, removed, added = diff_stitched_documents(left, right).evidence
    assert move.evidence_type == "DIFF_MOVE" and move.metadata["modified_inside_move"]
    assert change.parent_evidence_id == move.evidence_id
    assert removed.parent_evidence_id == added.parent_evidence_id == change.evidence_id
    removed, added = diff_stitched_documents(left, right, channels=["critical_fields"]).evidence
    assert removed.parent_evidence_id is added.parent_evidence_id is None
    assert removed.anchors[0]["logical_path"].endswith("/cell/1/1/1/1")
    assert added.anchors[0]["logical_path"].endswith("/cell/1/2/1/1")
    unchanged = doc([value, ""], 2)
    assert not diff_stitched_documents(left, unchanged, channels=["critical_fields"]).evidence


@pytest.mark.parametrize(
    ("old", "new"), [("12万元", "15万元"), ("壹拾\n贰元叁角伍分", "壹拾\n贰元叁角陆分")]
)
def test_scaled_amount_only_uses_its_own_cell_and_keeps_both_locations(old, new):
    def doc(value):
        page = _table_page(2, ["𠀀报价", "12", "万元", value])
        return mineru.build_document([page], separate_hf=True, is_pdf=True)[0]

    left, right = doc(old), doc(new)
    (change,) = diff_stitched_documents(left, right, channels=["critical_fields"]).evidence
    assert (change.old_text, change.new_text) == (old, new)
    for source, anchor, raw in zip((left, right), change.anchors, (old, new), strict=True):
        extracted = runner.ExtractedInputDoc("id", None, "target", "sample", "pdf", 1, 1, source)
        assert [f.raw_text for f in extracted.critical_fields] == [raw]
        assert anchor["unit_index"] == 2 and anchor["logical_path"].endswith("/cell/1/4/1/1")
        assert source.body_text[anchor["char_start"] : anchor["char_end"]] == raw
        assert anchor["utf16_start"] == anchor["char_start"] + 1
        assert anchor["utf16_end"] == anchor["char_end"] + 1


def test_multiple_amounts_in_one_cell_preserve_unchanged_values():
    def doc(value):
        page = _table_page(1, ["费用", value])
        return mineru.build_document([page], separate_hf=True, is_pdf=True)[0]

    left = doc("100元、200元、300元")
    right = doc("100元、150元、200元、300元")
    for a, b, side in [(left, right, "B"), (right, left, "A")]:
        (change,) = diff_stitched_documents(a, b, channels=["critical_fields"]).evidence
        assert (change.old_text or change.new_text) == "150元"
        (anchor,) = change.anchors
        assert anchor["side"] == side and anchor["logical_path"].endswith("/cell/1/2/1/1")
        assert right.body_text[anchor["char_start"] : anchor["char_end"]] == "150元"


@pytest.mark.parametrize("separator", [None, "\n", "\t", " ", "  "])
def test_table_boundaries_apply_to_similarity_and_diff(separator):
    grid = separator is None

    def doc(number):
        page = _table_page(1, ["最高得1", "8.7分", "100", "元", "费用为" + number + "元"])
        if not grid:
            block = page["blocks"][0]
            block.pop("table_cells")
            block.update(table_grid_review=True, text=block["text"].replace("\t", separator))
            assert mineru.coverage_gap([block], None) == "MINERU_TABLE_GRID_REVIEW"
        return mineru.build_document([page], separate_hf=True, is_pdf=True)[0]

    left, right = doc("200"), doc("210")
    extracted = runner.ExtractedInputDoc("id", None, "target", "sample", "pdf", 1, 1, left)
    assert not any(
        f.field_type == "score" or f.raw_text.startswith("100") for f in extracted.critical_fields
    )
    fields = diff_stitched_documents(left, right, channels=["critical_fields"]).evidence
    assert len(fields) == (1 if grid else 2)
    assert all(("/cell/" in a["logical_path"]) == grid for e in fields for a in e.anchors)
    if not grid:
        assert all(len(e.anchors) == 1 for e in fields)


def test_cross_medium_table_fields_deduplicate_unchanged_values_and_ignore_logical_only_grid_diff():
    """跨介质表格：一侧无网格或周边多空格标点时，不将未变字段拆成假增删；同原页网格但仅一侧有整表路径时仍逐格配对。"""
    # 1. 左侧有网格，右侧无网格，且右侧多出标点/空格，仅 200元 -> 250元 真变，10分 与 不得 未变。
    left_page = _table_page(1, ["评分标准：满分10分，不得缺项", "费用200元"])
    right_page = _table_page(1, ["评分标准:满分10分,不得缺项。", "费用250元"])
    right_page["blocks"][0].pop("table_cells")
    right_page["blocks"][0]["table_grid_review"] = True
    left = mineru.build_document([left_page], separate_hf=True, is_pdf=True)[0]
    right = mineru.build_document([right_page], separate_hf=True, is_pdf=True)[0]
    fields = diff_stitched_documents(left, right, channels=["critical_fields"]).evidence
    assert {(e.field_name, e.old_text, e.new_text) for e in fields} == {
        ("amount", "200元", None),
        ("amount", None, "250元"),
    }
    assert all(len(e.anchors) == 1 for e in fields)

    # 2. 两侧原页网格完全一致，仅左侧带 /logical/ 续表坐标，改动金额应精准配成 1 条双侧修改。
    p_a = _table_page(2, ["项目甲", "120000元"])
    for cell in p_a["blocks"][0]["table_cells"]:
        cell.update(logical_row=5, logical_column=cell["column"], logical_colspan=1)
    p_b = _table_page(2, ["项目甲", "130000元"])
    doc_a = mineru.build_document([p_a], separate_hf=True, is_pdf=True)[0]
    doc_b = mineru.build_document([p_b], separate_hf=True, is_pdf=True)[0]
    (mod,) = diff_stitched_documents(doc_a, doc_b, channels=["critical_fields"]).evidence
    assert (mod.old_text, mod.new_text) == ("120000元", "130000元")
    assert mod.anchors[0]["logical_path"].endswith("/cell/1/2/1/1/logical/5/2/1")
    assert mod.anchors[1]["logical_path"].endswith("/cell/1/2/1/1")


def test_table_cell_export_and_redaction(project, sdk, monkeypatch):
    client, _ = project
    payloads = {}

    def upload(role, amount):
        pdf = _pdf(role, "second")
        first = _table_page(1, ["项目", "金额"], logical_html="<table/>")
        second = _table_page(2, ["合同总金额", amount], table_prev=[1, 0], continues_prev=True)
        for page in (first, second):
            for cell in page["blocks"][0]["table_cells"]:
                cell.update(
                    logical_row=page["page"], logical_column=cell["column"], logical_colspan=1
                )
        payloads[pdf] = [first, second]
        return _file(project, pdf, role + ".pdf", role)

    monkeypatch.setattr(
        mineru,
        "parse_document",
        lambda **kw: mineru.MineruParseResult(pages=payloads[kw["pdf"].read_bytes()], runtime={}),
    )
    files = [upload("reference", "120000元"), upload("target", "125000元")]
    body = _body(files, ["critical_fields"], overrides=ENGINE)
    for _ in range(2):
        base, _, _, (event,) = _run(project, body)
        expected = "mineru/table_body/0/cell/1/2/1/1/logical/2/2/1"
        assert len(event["anchors"]) == 2
        assert all(a["unit_index"] == 2 and a["logical_path"] == expected for a in event["anchors"])
        for reveal in (False, True):
            export = client.post(
                base + "/exports",
                json={
                    "format": "json",
                    "reveal_metadata": reveal,
                    "reveal_images": False,
                },
            )
            report = client.get(export.json()["download_url"]).json()
            (saved,) = report["pairs"][0]["evidence"]
            assert [a["logical_path"] for a in saved["anchors"]] == [
                expected if reveal else None
            ] * 2


def test_local_table_grid_and_plain_text():
    if not (mineru.RUNTIME / "mineru-env").is_dir():
        pytest.skip("未部署可选的本地 MinerU 环境")
    code = r"""
import runpy, sys
worker = runpy.run_path(sys.argv[1])
def table(content, **extra):
    item = {"index": 0, "type": "table_body", **extra}
    item["text"] = worker["_table_content"](item, content)
    return item

def index(a, b, page=2):
    worker["_index_tables"]([{"page": 1, "blocks": [a]}, {"page": page, "blocks": [b]}])

plain = "1 < 3   100元\n最高得18.7分"
p = table(plain)
assert p["text"] == plain and p["table_grid_review"]
first = '<tr><td rowspan="2">类别</td><td>金额</td></tr><tr><td>100元</td></tr>'
second = '<tr><td>类别二</td><td>200元</td></tr>'
def html(s): return "<table>" + s + "</table>"
a = table(html(first), logical_html=html(first + second))
b = table(html(second), table_prev=[1, 0], continues_prev=True)
index(a, b)
assert a["table_cells"][2]["column"] == 2 and a["table_cells"][0]["rowspan"] == 2
cell = b["table_cells"][1]
assert cell["logical_row"] == 3 and cell["logical_column"] == 2
assert b["text"][cell["start"]:cell["end"]] == "200元"
for fragment in [first + second, second.replace("200", "300")]:
    a = table(html(first), logical_html=html(first + second))
    b = table(html(fragment), table_prev=[1, 0], continues_prev=True)
    index(a, b)
    assert all(x["table_grid_review"] and x["table_cells"] for x in (a, b))
    assert not any("logical_row" in c for x in (a, b) for c in x["table_cells"])

a = table(html(first), logical_html=html(first + second))
b = table(html(second), table_prev=[1, 0], continues_prev=True)
index(a, b, 3)
assert all(x["table_grid_review"] and "table_cells" not in x for x in (a, b))
a = table(html(first), logical_html=html(first + second), continues_prev=True)
b = table(html(second), table_prev=[1, 0], continues_prev=True)
index(a, b)
assert all(x["table_grid_review"] and "table_cells" not in x for x in (a, b))
for invalid in ("grid", "text", "merged"):
    a = table(html(first), logical_html=html(first + second) if invalid != "merged" else "<table/>")
    broken = second + "<tr><td>少一格</td></tr>" if invalid == "grid" else second
    b = table(html(broken), table_prev=[1, 0], continues_prev=True)
    if invalid == "text":
        b["text"] += "额外文字"
    index(a, b)
    assert all(x["table_grid_review"] for x in (a, b))
    assert a["table_cells"] and ("table_cells" in b) == (invalid == "merged")
    assert not any("logical_row" in c for x in (a, b) for c in x.get("table_cells", []))
"""
    subprocess.run(
        [mineru._python(), "-I", "-X", "utf8", "-c", code, mineru.WORKER],
        env=mineru._environment(),
        check=True,
        timeout=60,
    )


def test_local_repeated_table_header_keeps_original_text_and_amount_anchors():
    if not (mineru.RUNTIME / "mineru-env").is_dir():
        pytest.skip("未部署可选的本地 MinerU 环境")
    code = r"""
import json, runpy, sys
worker = runpy.run_path(sys.argv[1])
def row(a, b): return f"<tr><td>{a}</td><td>{b}</td></tr>"
def html(rows): return f"<table>{rows}</table>"
header = row("📌项目", "金额")
def index(amount, count=3, head=header, tail=header, extra=""):
    rows = [row("甲", "100元"), row("乙", amount), row("丙", "300元")][:count]
    pages = []
    for i, body in enumerate(rows):
        block = {"index": 0, "type": "table_body", "continues_prev": bool(i)}
        if i:
            block["table_prev"] = [i, 0]
        else:
            block["logical_html"] = html(head + "".join(rows) + extra)
        content = html((tail if i else head) + body + (extra if i == 1 else ""))
        block["text"] = worker["_table_content"](block, content)
        pages.append({"page": i+1, "blocks": [block]})
    worker["_index_tables"](pages)
    result = [page["blocks"][0] for page in pages]
    assert all(b["table_grid_review"] and b["table_cells"] for b in result)
    return result

for head, tail, extra in [
    (header, row("📌项目", "总额"), ""),
    (row("", " "), row("", " "), ""),
    (header, header, header),
    (header, '<tr><td colspan="2">📌项目金额</td></tr>', ""),
]:
    blocks = index("200元", 2, head, tail, extra)
    assert not any("logical_row" in c for b in blocks for c in b["table_cells"])
blocks = index("200元", 2)
assert blocks[1]["table_cells"][-1]["logical_row"] == 3
print(json.dumps([index("200元"), index("250元")]))
"""
    output = subprocess.check_output(
        [mineru._python(), "-I", "-X", "utf8", "-c", code, mineru.WORKER],
        env=mineru._environment(),
        timeout=60,
    )
    docs = []
    for blocks in json.loads(output):
        pages = []
        for number, block in enumerate(blocks, 1):
            assert mineru.coverage_gap([block], None) == "MINERU_TABLE_GRID_REVIEW"
            cells = block["table_cells"]
            assert cells[-1]["logical_row"] == number + 1
            if number > 1:
                assert all("logical_row" not in c for c in cells[:2])
            pages.append(_page(number, _block("", "table_body") | block))
        doc, uncertain = mineru.build_document(pages, separate_hf=True, is_pdf=True)
        assert not uncertain and doc.body_text.count("📌项目\t金额") == 3
        docs.append(doc)
    left, right = docs
    assert align_table_breaks(left, right)[0].keys == [(0, 0), (0, 1), (0, 2)]
    (change,) = diff_stitched_documents(left, right, channels=["critical_fields"]).evidence
    assert (change.old_text, change.new_text) == ("200元", "250元")
    for anchor, doc, value in zip(change.anchors, docs, ("200元", "250元"), strict=True):
        assert anchor["unit_index"] == 2
        assert anchor["logical_path"].endswith("/cell/2/2/1/1/logical/3/2/1")
        assert doc.body_text[anchor["char_start"] : anchor["char_end"]] == value
        assert anchor["utf16_start"] == anchor["char_start"] + 2


def test_repeated_header_repaginated_and_row_edits_align_without_header_noise():
    """已由 DocVortex 核实的重复表头续表应支持跨分页重排与增删行对齐，不产生重复表头假差异。"""
    def repeated_pages(rows, cuts, first=1):
        pages = []
        start = 0
        header = rows[0]
        for page, stop in enumerate((*cuts, len(rows)), first):
            lines, cells = [], []
            offset = 0
            local_row = 1
            if start:
                head_part = _table_page(page, header)["blocks"][0]
                lines.append(head_part["text"])
                for cell in head_part["table_cells"]:
                    cell.update(row=local_row, start=offset + cell["start"], end=offset + cell["end"])
                    cells.append(cell)
                offset += len(head_part["text"]) + 1
                local_row += 1
            for row in range(start, stop):
                part = _table_page(page, rows[row])["blocks"][0]
                lines.append(part["text"])
                for cell in part["table_cells"]:
                    cell.update(
                        row=local_row, start=offset + cell["start"], end=offset + cell["end"]
                    )
                    if cuts:
                        cell.update(
                            logical_row=row + 1, logical_column=cell["column"], logical_colspan=1
                        )
                    cells.append(cell)
                offset += len(part["text"]) + 1
                local_row += 1
            extra = {"table_grid_review": True, "table_repeated_header_rows": 1} if cuts else {}
            block = _block("\n".join(lines), "table_body", table_cells=cells, **extra)
            if start:
                block.update(continues_prev=True, table_prev=[page - 1, 0])
            elif cuts:
                block["logical_html"] = "<table/>"
            pages.append(_page(page, block))
            start = stop
        return pages

    rows = [
        ["📌项目", "金额"],
        ["窗帘", "500元"],
        ["灯具", "600元"],
        ["柜台", "700元"],
        ["管线", "800元"],
    ]
    left = mineru.build_document(repeated_pages(rows, (2,)), separate_hf=True, is_pdf=True)[0]
    for cuts in ((), (3,), (2, 4)):
        same = mineru.build_document(repeated_pages(rows, cuts), separate_hf=True, is_pdf=True)[0]
        assert not diff_stitched_documents(left, same).evidence

    edited = [*rows[:2], ["桌椅", "900元"], rows[2], ["柜台", "750元"]]
    right = mineru.build_document(repeated_pages(edited, (3,)), separate_hf=True, is_pdf=True)[0]
    res = diff_stitched_documents(left, right)
    assert res.unique_event_counts == {"DIFF_ADD": 1, "DIFF_DEL": 1, "DIFF_MOD": 1, "DIFF_MOVE": 0}
    fields = [e for e in res.evidence if e.channel == "critical_fields"]
    assert {(e.old_text, e.new_text) for e in fields} == {
        ("700元", "750元"), (None, "900元"), ("800元", None)
    }
    mod = next(e for e in fields if e.old_text == "700元")
    assert mod.anchors[0]["unit_index"] == 2
    assert mod.anchors[0]["logical_path"].endswith("/cell/3/2/1/1/logical/4/2/1")
    assert mod.anchors[1]["unit_index"] == 2
    assert mod.anchors[1]["logical_path"].endswith("/cell/3/2/1/1/logical/5/2/1")


def test_local_docvortex_multirow_repeated_header_reconciliation():
    """验证 mineru_worker 直接消费 DocVortex 原生表头检测，支持多行复合（含 rowspan/colspan）重复表头。"""
    if not (mineru.RUNTIME / "mineru-env").is_dir():
        pytest.skip("未部署可选的本地 MinerU 环境")
    code = r"""
import runpy, sys
worker = runpy.run_path(sys.argv[1])
head = (
    '<tr><th rowspan="2">项目</th><th colspan="2">报价</th></tr>'
    '<tr><th>单价</th><th>总价</th></tr>'
)
r1 = '<tr><td>安装</td><td>100元</td><td>200元</td></tr>'
r2 = '<tr><td>维保</td><td>150元</td><td>300元</td></tr>'
def html(s): return f"<table>{s}</table>"
a = {"index": 0, "type": "table_body", "continues_prev": False, "logical_html": html(head + r1 + r2)}
a["text"] = worker["_table_content"](a, html(head + r1))
b = {"index": 0, "type": "table_body", "continues_prev": True, "table_prev": [1, 0]}
b["text"] = worker["_table_content"](b, html(head + r2))
worker["_index_tables"]([{"page": 1, "blocks": [a]}, {"page": 2, "blocks": [b]}])
assert a["table_grid_review"] and b["table_grid_review"]
assert a["table_repeated_header_rows"] == 2 and b["table_repeated_header_rows"] == 2
assert all("logical_row" not in c for c in b["table_cells"][:4])
assert [c["logical_row"] for c in b["table_cells"][4:]] == [4, 4, 4]
assert b["text"][b["table_cells"][-1]["start"]:b["table_cells"][-1]["end"]] == "300元"
"""
    subprocess.run(
        [mineru._python(), "-I", "-X", "utf8", "-c", code, mineru.WORKER],
        env=mineru._environment(),
        check=True,
        timeout=60,
    )


def test_ofd_delegates_parsing_to_mineru_and_keeps_audit_gaps(project, tmp_path, monkeypatch):
    """OFD 正文走 MinerU flash 解析，签章/缺字体/图片审计缺口由 ofd_adapter 保留。"""
    from tests.test_m2b_enhancements import _make_synthetic_ofd

    ofd_a = _make_synthetic_ofd(tmp_path / "a.ofd", include_missing_font=True, include_seal=True)
    ofd_b = _make_synthetic_ofd(tmp_path / "b.ofd", include_missing_font=False, include_seal=False)
    calls = []

    def parse(**kw):
        kw["check_active"]()
        calls.append((kw["tier"], kw["source_format"], kw["pages"]))
        amount = "180,000.00" if kw["pdf"].read_bytes() == ofd_a.read_bytes() else "195,000.00"
        return mineru.MineruParseResult(
            pages=[_page(1, _block(f"批复金额：人民币 {amount} 元整。"))], runtime={}
        )

    monkeypatch.setattr(
        mineru, "verify_runtime", lambda *a, **kw: {"mineru": "4.4.6", "manifest_sha256": "ofd-stub"}
    )
    monkeypatch.setattr(mineru, "parse_document", parse)
    inputs = [
        _file(project, ofd_a.read_bytes(), "a.ofd", "reference"),
        _file(project, ofd_b.read_bytes(), "b.ofd", "target"),
    ]
    _, summary, pair, events = _run(project, _body(inputs, ["text", "critical_fields"]))
    assert calls == [("flash", "ofd", [1]), ("flash", "ofd", [1])]
    assert pair["outcome"] == "CHANGES_FOUND"
    assert any(e["old"] and "180,000.00" in e["old"] and e["new"] and "195,000.00" in e["new"] for e in events)
    reasons = [g["reason"] for g in summary["gaps"]]
    assert any("OFD_SIGNATURE_VALIDITY_NOT_VERIFIED" in r for r in reasons)
    assert any("OFD_MISSING_FONT_NEEDS_REVIEW" in r for r in reasons)
    assert any("OFD_IMAGE_OBJECTS_REQUIRE_VISUAL_REVIEW" in r for r in reasons)


def test_local_mineru_repeated_table_header_api(project):
    if not (mineru.RUNTIME / "mineru-env").is_dir():
        pytest.skip("未部署可选的本地 MinerU 环境")
    # 两侧均带重复表头且分页位置不同（14 行 vs 17 行），第 15 项金额变更不应产生重复表头假差异。
    files = [
        _file(project, make_pricing_schedule(first_page_rows=14, amount=120000, repeat_header=True), "reference.pdf", "reference"),
        _file(project, make_pricing_schedule(first_page_rows=17, amount=125000, repeat_header=True), "target.pdf", "target"),
    ]
    body = _body(files, ["text", "critical_fields"], overrides=ENGINE)
    for _ in range(2):
        _, summary, pair, events = _run(project, body)
        assert pair["outcome"] == "CHANGES_FOUND"
        assert pair["metrics"]["unique_events"] == {
            "DIFF_ADD": 0, "DIFF_DEL": 0, "DIFF_MOD": 1, "DIFF_MOVE": 0
        }
        assert {(g["input_id"], g["page"], g["reason"]) for g in summary["gaps"]} == {
            (pair[key], page, "MINERU_TABLE_GRID_REVIEW")
            for key in ("input_a_id", "input_b_id")
            for page in (1, 2)
        }
        assert sorted(e["channel"] for e in events) == ["critical_fields", "text"]
        change = next(e for e in events if e["channel"] == "critical_fields")
        assert (change["old"], change["new"]) == ("120,000.00", "125,000.00")
        a, b = change["anchors"]
        assert (a["side"], a["unit_index"], b["side"], b["unit_index"]) == ("A", 2, "B", 1)
        assert a["logical_path"].endswith("/cell/3/4/1/1/logical/16/4/1")
        assert b["logical_path"].endswith("/cell/16/4/1/1/logical/16/4/1")
        assert a["polygon_json"] and b["polygon_json"]


def test_local_mineru_ofd_diff_api(project, tmp_path):
    """本地 MinerU 4.4.6 + DocVortex 原生解析两份合成 OFD 并通过 API 检出金额差异与审计缺口。"""
    if not (mineru.RUNTIME / "mineru-env").is_dir():
        pytest.skip("未部署可选的本地 MinerU 环境")
    import zipfile

    def build_ofd(path, amount: str, *, include_seal: bool):
        ofd_xml = f"""<?xml version="1.0" encoding="UTF-8"?>
<ofd:OFD xmlns:ofd="http://www.ofdspec.org/2016" DocType="OFD" Version="1.1">
  <ofd:DocBody>
    <ofd:DocInfo><ofd:DocID>vd-ofd-real</ofd:DocID></ofd:DocInfo>
    <ofd:DocRoot>Doc_0/Document.xml</ofd:DocRoot>
    {"<ofd:Signatures>Doc_0/Signs/Signatures.xml</ofd:Signatures>" if include_seal else ""}
  </ofd:DocBody>
</ofd:OFD>"""
        doc_xml = """<?xml version="1.0" encoding="UTF-8"?>
<ofd:Document xmlns:ofd="http://www.ofdspec.org/2016">
  <ofd:CommonData>
    <ofd:PageArea><ofd:PhysicalBox>0 0 210 297</ofd:PhysicalBox></ofd:PageArea>
    <ofd:PublicRes>PublicRes.xml</ofd:PublicRes>
  </ofd:CommonData>
  <ofd:Pages><ofd:Page ID="1" BaseLoc="Pages/Page_0/Content.xml"/></ofd:Pages>
</ofd:Document>"""
        pub_res = """<?xml version="1.0" encoding="UTF-8"?>
<ofd:Res xmlns:ofd="http://www.ofdspec.org/2016" BaseLoc="Res">
  <ofd:Fonts>
    <ofd:Font ID="10" FontName="SimSun" FamilyName="SimSun"/>
  </ofd:Fonts>
</ofd:Res>"""
        page_xml = f"""<?xml version="1.0" encoding="UTF-8"?>
<ofd:Page xmlns:ofd="http://www.ofdspec.org/2016">
  <ofd:Content>
    <ofd:Layer ID="1">
      <ofd:TextObject ID="2" Font="10" Size="4.2" Boundary="15 20 160 10">
        <ofd:TextCode X="0" Y="4">公文编号：VD-OFD-2026-001</ofd:TextCode>
      </ofd:TextObject>
      <ofd:TextObject ID="3" Font="10" Size="4.2" Boundary="15 40 160 10">
        <ofd:TextCode X="0" Y="4">批复金额：人民币 {amount} 元整。</ofd:TextCode>
      </ofd:TextObject>
    </ofd:Layer>
  </ofd:Content>
</ofd:Page>"""
        sigs_xml = """<?xml version="1.0" encoding="UTF-8"?>
<ofd:Signatures xmlns:ofd="http://www.ofdspec.org/2016">
  <ofd:Signature ID="s1" Type="Seal" BaseLoc="Sign_0/Signature.xml"/>
</ofd:Signatures>"""
        with zipfile.ZipFile(path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
            zf.writestr("OFD.xml", ofd_xml)
            zf.writestr("Doc_0/Document.xml", doc_xml)
            zf.writestr("Doc_0/PublicRes.xml", pub_res)
            zf.writestr("Doc_0/Pages/Page_0/Content.xml", page_xml)
            if include_seal:
                zf.writestr("Doc_0/Signs/Signatures.xml", sigs_xml)
        return path.read_bytes()

    inputs = [
        _file(project, build_ofd(tmp_path / "old.ofd", "180,000.00", include_seal=True), "old.ofd", "reference"),
        _file(project, build_ofd(tmp_path / "new.ofd", "195,000.00", include_seal=False), "new.ofd", "target"),
    ]
    _, summary, pair, events = _run(project, _body(inputs, ["text", "critical_fields"]))
    assert summary["actual_backend"]["ocr_engine"] == "mineru"
    assert summary["actual_backend"]["tier"] == "flash"
    assert pair["outcome"] == "CHANGES_FOUND"
    assert any(
        e["channel"] == "critical_fields"
        and e["field"] == "amount"
        and "180,000.00" in (e["old"] or "")
        and "195,000.00" in (e["new"] or "")
        for e in events
    )
    assert any("OFD_SIGNATURE_VALIDITY_NOT_VERIFIED" in g["reason"] for g in summary["gaps"])


def test_local_mineru_repaginated_table_api(project):
    if not (mineru.RUNTIME / "mineru-env").is_dir():
        pytest.skip("未部署可选的本地 MinerU 环境")
    client, _ = project
    reference = _file(
        project, make_pricing_schedule(first_page_rows=14, amount=120000), "A.pdf", "reference"
    )
    channels = ["text", "critical_fields", "header_footer"]
    for amount in (120000, 125000):
        target = _file(
            project, make_pricing_schedule(first_page_rows=17, amount=amount), f"B-{amount}.pdf"
        )
        body = _body([reference, target], channels, overrides=ENGINE)
        previous = None
        for _ in range(2):
            base, summary, pair, events = _run(project, body)
            assert summary["actual_backend"]["tier"] == "basic"
            assert summary["fully_checked_units"] == summary["selected_units"] == 4
            if amount == 120000:
                assert not events and pair["outcome"] == "NO_CHANGE_FOUND"
                continue
            assert pair["metrics"]["unique_events"]["DIFF_MOD"] == 1
            assert sorted(e["channel"] for e in events) == ["critical_fields", "text"]
            change = next(e for e in events if e["channel"] == "critical_fields")
            assert (change["old"], change["new"]) == ("120,000.00", "125,000.00")
            a, b = change["anchors"]
            assert (a["side"], a["unit_index"], b["side"], b["unit_index"]) == ("A", 2, "B", 1)
            assert a["logical_path"].endswith("/cell/2/4/1/1/logical/16/4/1")
            assert b["logical_path"].endswith("/cell/16/4/1/1/logical/16/4/1")
            assert a["polygon_json"] and b["polygon_json"]
            export = client.post(base + "/exports", json={"format": "json", "reveal_images": False})
            report = client.get(export.json()["download_url"]).json()
            saved = next(
                e
                for e in report["pairs"][0]["evidence"]
                if e["evidence_id"] == change["evidence_id"]
            )
            for anchor, live in zip(saved["anchors"], (a, b), strict=True):
                assert anchor == {key: live[key] for key in anchor}
            locations = [tuple(anchor[k] for k in LOCATION) for anchor in saved["anchors"]]
            if previous:
                assert previous == locations
            previous = locations


def test_local_mineru_table_row_edits_api(project):
    if not (mineru.RUNTIME / "mineru-env").is_dir():
        pytest.skip("未部署可选的本地 MinerU 环境")
    client, _ = project
    left = make_pricing_schedule(first_page_rows=14, amount=120000, omit_item=10)
    right = make_pricing_schedule(first_page_rows=17, amount=125000, omit_item=21)
    inputs = [_file(project, left, "A.pdf", "reference"), _file(project, right, "B.pdf")]
    body = _body(inputs, ["text", "critical_fields"], overrides=ENGINE)
    previous = None
    for _ in range(2):
        base, summary, pair, events = _run(project, body)
        assert summary["fully_checked_units"] == summary["selected_units"] == 4
        assert pair["metrics"]["unique_events"] == {
            "DIFF_ADD": 1, "DIFF_DEL": 1, "DIFF_MOD": 1, "DIFF_MOVE": 0
        }
        assert sorted(e["type"] for e in events if e["channel"] == "text") == [
            "DIFF_ADD", "DIFF_DEL", "DIFF_MOD"
        ]
        fields = [e for e in events if e["channel"] == "critical_fields"]
        assert {(e["old"], e["new"]) for e in fields} == {
            ("120,000.00", "125,000.00"), ("18,300.00", None), (None, "15,000.00")
        }
        anchors = {e["old"]: e["anchors"] for e in fields}
        a, b = anchors["120,000.00"]
        assert (a["unit_index"], b["unit_index"]) == (2, 1)
        assert a["logical_path"].endswith("/cell/1/4/1/1/logical/15/4/1")
        assert b["logical_path"].endswith("/cell/16/4/1/1/logical/16/4/1")
        assert anchors["18,300.00"][0]["logical_path"].endswith("/cell/7/4/1/1/logical/21/4/1")
        assert anchors[None][0]["logical_path"].endswith("/cell/11/4/1/1/logical/11/4/1")
        export = client.post(base + "/exports", json={"format": "json", "reveal_images": False})
        saved = client.get(export.json()["download_url"]).json()["pairs"][0]["evidence"]
        live = {e["evidence_id"]: e["anchors"] for e in events}
        locations = []
        for event in saved:
            for anchor, source in zip(event["anchors"], live[event["evidence_id"]], strict=True):
                assert anchor == {k: source[k] for k in anchor}
                locations.append(tuple(anchor[k] for k in LOCATION))
        assert len(locations) == 8
        if previous:
            assert previous == locations
        previous = locations


@pytest.mark.parametrize("tier", ["flash", "basic"])
def test_local_mineru_reads_amount_under_stamp(tmp_path, tier):
    if not (mineru.RUNTIME / "mineru-env").is_dir():
        pytest.skip("未部署可选的本地 MinerU 环境")
    # 将无章页栅格化后再盖章，排除 PDF 原生文字层直接提供金额的可能。
    base = tmp_path / "base.pdf"
    base.write_bytes(_shared_stamp_pdf())
    with PdfAdapter(base) as pdf:
        scan = Image.fromarray(pdf.render_page(3, dpi=216, draw_annots=False).image_rgb)
    path = tmp_path / "signed.pdf"
    path.write_bytes(_shared_stamp_pdf(scan=scan))
    with PdfAdapter(path) as pdf:
        report, pixels = pdf.inspect_for_mineru(1)
        assert not report.native_text.strip()
        assert np.all(pixels[150:205, 50:200] == [255, 0, 0])
    (page,) = mineru.parse_document(
        pdf=path, frames={}, pages=[1], tier=tier, directory=tmp_path, check_active=lambda: None
    ).pages
    assert page["ocr_hidden_annotations"] == [0]
    assert "120,000.00" in mineru.physical_text(page)


def test_local_mineru_sdk(tmp_path):
    if not (mineru.RUNTIME / "mineru-env").is_dir():
        pytest.skip("未部署可选的本地 MinerU 环境")
    mineru.verify_runtime()
    hw = mineru.probe_hardware(use_cache=False)
    assert hw["available"] is True and hw["cpu_count"] >= 1
    assert "CPUExecutionProvider" in (hw.get("onnx", {}).get("providers") or [])
    image = make_contract_scan_image()
    result = mineru.parse_document(
        pdf=None,
        frames={3: image},
        pages=[3],
        tier="flash",
        directory=tmp_path,
        check_active=lambda: None,
    )
    pages = result.pages
    assert [p["page"] for p in pages] == [3]
    assert result.runtime["small_backend"] == "onnx"
    assert len(mineru.physical_text(pages[0]).strip()) > 40
    assert any(b["bbox"] for b in pages[0]["blocks"])
    # 再次解析复用常驻子进程并验证临时目录已清理
    pages2 = mineru.parse_document(
        pdf=None,
        frames={4: image},
        pages=[4],
        tier="flash",
        directory=tmp_path,
        check_active=lambda: None,
    ).pages
    assert [p["page"] for p in pages2] == [4]
    mineru.close_worker()
    assert not list(tmp_path.iterdir())


def _build_fake_mineru_env(
    root: Path,
    *,
    ort_dist: str = "onnxruntime-1.32.0",
    with_torch: bool = False,
    with_onnx_models: bool = True,
    with_torch_models: bool = False,
    corrupt_model: bool = False,
):
    import os

    manifest = json.loads(mineru.MANIFEST.read_text(encoding="utf-8"))
    env_dir = root / "custom-env"
    py = env_dir / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
    py.parent.mkdir(parents=True, exist_ok=True)
    py.write_bytes(b"fake-python")
    site = env_dir / ("Lib/site-packages" if os.name == "nt" else "lib/python3.11/site-packages")
    for name, ver in manifest["packages"].items():
        meta = site / f"{name}-{ver}.dist-info/METADATA"
        meta.parent.mkdir(parents=True, exist_ok=True)
        meta.write_text(f"Name: {name}\nVersion: {ver}\n", encoding="utf-8")
    if ort_dist:
        meta = site / f"{ort_dist}.dist-info/METADATA"
        meta.parent.mkdir(parents=True, exist_ok=True)
        meta.write_text("Metadata-Version: 2.1\n", encoding="utf-8")
    if with_torch:
        meta = site / "torch-2.6.0.dist-info/METADATA"
        meta.parent.mkdir(parents=True, exist_ok=True)
        meta.write_text("Name: torch\nVersion: 2.6.0\n", encoding="utf-8")
    dict_file = site / "mineru/model/ocr/data/ppocrv6_dict.txt"
    dict_file.parent.mkdir(parents=True, exist_ok=True)
    dict_file.write_bytes(b"fake-dict")

    model_base = root / "custom-models"
    if with_onnx_models:
        onnx_dir = model_base / "MinerU-4_models_onnx"
        for rel in manifest["models"]:
            f = onnx_dir / rel
            f.parent.mkdir(parents=True, exist_ok=True)
            f.write_bytes(b"" if corrupt_model else b"model-payload")
    if with_torch_models:
        torch_dir = model_base / "MinerU-4_models_torch"
        for rel in manifest["torch_required_paths"]:
            target = torch_dir / rel
            if target.suffix:
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(b"torch-weight")
            else:
                target.mkdir(parents=True, exist_ok=True)
                (target / "weights.bin").write_bytes(b"torch-dir-weight")
    return env_dir, model_base


def test_custom_model_path_and_multi_backend_verification(tmp_path):
    from backend.core.runtime_settings import RuntimeSettings

    env_dir, model_base = _build_fake_mineru_env(
        tmp_path, ort_dist="onnxruntime_directml-1.20.1", with_onnx_models=True
    )
    home_dir = tmp_path / "writable-home"

    # 严格 SHA-256 校验应拦截非官方假文件
    strict = RuntimeSettings(
        mineru_env_dir=str(env_dir),
        mineru_model_dir=str(model_base / "MinerU-4_models_onnx"),  # 直接指向子目录也应规范化
        mineru_home_dir=str(home_dir),
        verify_manifest=True,
    )
    with pytest.raises(mineru.MineruUnavailableError, match="校验失败"):
        mineru.verify_runtime(strict)

    # 关闭摘要校验时仍校验文件存在与非空，并接受 onnxruntime-directml 发行包
    relaxed = RuntimeSettings(
        mineru_env_dir=str(env_dir),
        mineru_model_dir=str(model_base / "MinerU-4_models_onnx"),
        mineru_home_dir=str(home_dir),
        verify_manifest=False,
        device_mode="auto",
        small_backend="onnx",
        intra_op_threads=4,
        inter_op_threads=2,
    )
    info = mineru.verify_runtime(relaxed)
    assert info["onnxruntime-directml"] == "1.20.1"
    assert info["model_base_dir"] == str(model_base.resolve())
    assert info["intra_op_threads"] == 4 and info["inter_op_threads"] == 2
    assert info["validated_backends"] == ["onnx"]

    # PyTorch 独显路径校验
    torch_root = tmp_path / "torch_case"
    env_t, base_t = _build_fake_mineru_env(
        torch_root, ort_dist="", with_torch=True, with_onnx_models=False, with_torch_models=True
    )
    torch_cfg = RuntimeSettings(
        mineru_env_dir=str(env_t),
        mineru_model_dir=str(base_t / "MinerU-4_models_torch"),
        mineru_home_dir=str(torch_root / "home"),
        verify_manifest=False,
        device_mode="gpu",
        small_backend="auto",
    )
    torch_info = mineru.verify_runtime(torch_cfg)
    assert torch_info["torch"] == "2.6.0"
    assert torch_info["validated_backends"] == ["torch"]


def test_hardware_environment_and_calibration_persistence(tmp_path, monkeypatch):
    from backend.core.runtime_settings import RuntimeSettings

    monkeypatch.setenv("CUDA_VISIBLE_DEVICES", "0")
    monkeypatch.setenv("HTTP_PROXY", "http://evil.invalid:8080")
    monkeypatch.setenv("MINERU_VL_API_KEY", "secret-should-not-leak")
    home_dir = tmp_path / "home"
    model_dir = tmp_path / "models"

    auto_cfg = RuntimeSettings(
        mineru_home_dir=str(home_dir),
        mineru_model_dir=str(model_dir),
        device_mode="auto",
        small_backend="auto",
        intra_op_threads=0,
        inter_op_threads=1,
    )
    env_auto = mineru._environment(auto_cfg)
    assert env_auto["MINERU_MODEL_SOURCE"] == "local"
    assert env_auto["MINERU_MODEL_BASE_DIR"] == str(model_dir.resolve())
    assert env_auto["MINERU_HOME"] == str(home_dir.resolve())
    assert env_auto["CUDA_VISIBLE_DEVICES"] == "0"
    assert "HTTP_PROXY" not in env_auto and "MINERU_VL_API_KEY" not in env_auto
    # auto 模式下通过离线 config.yaml 而非环境变量控制 onnx_device，使原生集显校准可持久化
    assert "MINERU_MODEL_ONNX_DEVICE" not in env_auto
    assert Path(env_auto["MINERU_CONFIG"]).is_file()
    assert int(env_auto["MINERU_INTRA_OP_NUM_THREADS"]) >= 1
    assert env_auto["MINERU_INTER_OP_NUM_THREADS"] == "1"

    cpu_cfg = RuntimeSettings(
        mineru_home_dir=str(home_dir),
        mineru_model_dir=str(model_dir),
        device_mode="cpu",
        small_backend="onnx",
        intra_op_threads=3,
        inter_op_threads=2,
    )
    env_cpu = mineru._environment(cpu_cfg)
    assert env_cpu["MINERU_MODEL_ONNX_DEVICE"] == "cpu"
    assert env_cpu["MINERU_DEVICE_MODE"] == "cpu"
    assert env_cpu["MINERU_INTRA_OP_NUM_THREADS"] == "3"
    assert env_cpu["MINERU_INTER_OP_NUM_THREADS"] == "2"
    assert env_cpu["OMP_NUM_THREADS"] == "3"


def test_runtime_settings_api_probe_persist_and_security(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient

    from backend.core.runtime_settings import RuntimeSettingsStore
    from backend.core.security import NetworkSecurityConfig
    from backend.main import create_app

    env_dir, model_base = _build_fake_mineru_env(tmp_path / "ok", with_onnx_models=True)
    monkeypatch.setattr(mineru, "probe_hardware", lambda *a, **kw: {"available": True, "cpu_count": 8})

    # 1. Local mode: probe, save, persist across reload, and respect env lock
    store = RuntimeSettingsStore(
        env_overrides={"inter_op_threads": 2},
        persistence_path=tmp_path / "data" / "runtime_settings.json",
    )
    app = create_app(data_dir=tmp_path / "data", runtime_settings=store)
    client = TestClient(app)

    initial = client.get("/api/v1/settings/runtime").json()
    assert initial["writable"] is True
    assert "inter_op_threads" in initial["locked_fields"]

    probed = client.post(
        "/api/v1/settings/runtime/probe",
        json={
            "mineru_env_dir": str(env_dir),
            "mineru_model_dir": str(model_base),
            "verify_manifest": False,
            "device_mode": "gpu",
        },
    )
    assert probed.status_code == 200
    assert probed.json()["mineru"]["available"] is True
    # 试检不落盘
    assert client.get("/api/v1/settings/runtime").json()["settings"]["mineru_model_dir"] is None

    # 修改被环境变量锁定的字段应返回 422
    locked_resp = client.put("/api/v1/settings/runtime", json={"inter_op_threads": 4})
    assert locked_resp.status_code == 422

    saved = client.put(
        "/api/v1/settings/runtime",
        json={
            "mineru_env_dir": str(env_dir),
            "mineru_model_dir": str(model_base / "MinerU-4_models_onnx"),
            "verify_manifest": False,
            "device_mode": "cpu",
            "intra_op_threads": 4,
        },
    )
    assert saved.status_code == 200
    assert saved.json()["mineru"]["available"] is True
    assert saved.json()["settings"]["intra_op_threads"] == 4
    caps = client.get("/api/v1/capabilities").json()
    assert caps["mineru"]["available"] is True and caps["mineru"]["custom_model_dir"] is True

    # 2. LAN mode: non-admin user cannot modify settings
    lan_app = create_app(
        data_dir=tmp_path / "lan_data",
        network_config=NetworkSecurityConfig(
            mode="lan", host="127.0.0.1", port=8443, allow_insecure_lan_http=True
        ),
    )
    lan_client = TestClient(lan_app)
    denied = lan_client.put(
        "/api/v1/settings/runtime",
        headers={"X-VeriDiff-User": "regular_viewer"},
        json={"device_mode": "cpu"},
    )
    assert denied.status_code == 403


def test_all_four_mineru_tiers_availability_and_api_gating(project, tmp_path, monkeypatch):
    from backend.core.runtime_settings import RuntimeSettings

    client, url = project
    env_dir, model_base = _build_fake_mineru_env(tmp_path / "tiers", with_onnx_models=True)
    cfg = RuntimeSettings(
        mineru_env_dir=str(env_dir),
        mineru_model_dir=str(model_base),
        mineru_home_dir=str(tmp_path / "tiers_home"),
        verify_manifest=False,
    )

    # 1. 无 VLM 权重时仅开放 flash / basic
    rt_basic = mineru.verify_runtime(cfg)
    assert rt_basic["vlm_available"] is False
    assert rt_basic["available_tiers"] == ["flash", "basic"]
    with pytest.raises(mineru.MineruUnavailableError, match="standard"):
        mineru.require_tier_available(rt_basic, "standard")

    # 2. 放入 mineru-llama-cpp 与 GGUF 权重后自动开放 4 个档位
    import os

    site = env_dir / ("Lib/site-packages" if os.name == "nt" else "lib/python3.11/site-packages")
    meta = site / "mineru_llama_cpp-0.2.3.dist-info/METADATA"
    meta.parent.mkdir(parents=True, exist_ok=True)
    meta.write_text("Name: mineru-llama-cpp\nVersion: 0.2.3\n", encoding="utf-8")
    gguf_dir = model_base / "MinerU2.5-Pro-2605-1.2B-GGUF"
    gguf_dir.mkdir(parents=True, exist_ok=True)
    (gguf_dir / "MinerU2.5-Pro-2605-1.2B-Q8_0.gguf").write_bytes(b"gguf-main")
    (gguf_dir / "mmproj-MinerU2.5-Pro-2605-1.2B-Q8_0.gguf").write_bytes(b"gguf-mmproj")

    rt_vlm = mineru.verify_runtime(cfg)
    assert rt_vlm["vlm_available"] is True
    assert rt_vlm["vlm_engines"] == ["llama-cpp"]
    assert rt_vlm["available_tiers"] == ["flash", "basic", "standard", "advanced"]
    for tier in ("flash", "basic", "standard", "advanced"):
        mineru.require_tier_available(rt_vlm, tier)
    assert mineru._environment(cfg)["MINERU_MODEL_VLM_SERVER_URL"] == ""

    # 3. API 任务门禁：缺 VLM 权重选 standard/advanced 返回 422 MINERU_TIER_UNAVAILABLE；就绪后可运行并按档位隔离缓存
    body = _similarity(project)
    calls = []

    def parse(**kw):
        kw["check_active"]()
        calls.append(kw["tier"])
        return mineru.MineruParseResult(
            pages=[_page(i, _block(TEXT)) for i in kw["pages"]], runtime={"small_backend": "onnx"}
        )

    monkeypatch.setattr(mineru, "parse_document", parse)
    monkeypatch.setattr(mineru, "verify_runtime", lambda *a, **kw: rt_basic)
    denied = client.post(url + "/jobs", json=dict(body, overrides={"ocr": {"tier": "standard"}}))
    assert denied.status_code == 422 and "MINERU_TIER_UNAVAILABLE" in denied.text

    monkeypatch.setattr(mineru, "verify_runtime", lambda *a, **kw: rt_vlm)
    for tier in ("standard", "advanced"):
        _, summary, _, _ = _run(project, dict(body, overrides={"ocr": {"tier": tier}}))
        assert summary["actual_backend"]["tier"] == tier
    assert calls == ["standard", "advanced"]


@pytest.mark.parametrize("tier", ["standard", "advanced"])
def test_local_mineru_vlm_tiers_availability(tmp_path, tier):
    """高档位 VLM 实测耗时较长，默认跳过；仅在显式设置 VERIDIFF_TEST_VLM=1 时验证可用性。"""
    import os

    if os.getenv("VERIDIFF_TEST_VLM") != "1":
        pytest.skip("高档位 VLM 可用性实测默认跳过，需设置 VERIDIFF_TEST_VLM=1")
    if not (mineru.RUNTIME / "mineru-env").is_dir():
        pytest.skip("未部署可选的本地 MinerU 环境")
    rt = mineru.verify_runtime()
    if not rt.get("vlm_available"):
        pytest.skip("本地未安装 MinerU2.5-Pro-2605-1.2B-GGUF VLM 权重")
    image = make_contract_scan_image()
    result = mineru.parse_document(
        pdf=None,
        frames={1: image},
        pages=[1],
        tier=tier,
        directory=tmp_path,
        check_active=lambda: None,
    )
    assert [p["page"] for p in result.pages] == [1]
    assert "120,000" in mineru.physical_text(result.pages[0])
    mineru.close_worker()


def test_manage_models_export_bundle_and_portable_python(tmp_path):
    import zipfile

    from backend.core.runtime_settings import RuntimeSettings
    from tools import manage_models

    # 1. 验证便携式独立 Python（根目录 python.exe / bin/python3.11）优先识别
    portable_env = tmp_path / "portable-env"
    portable_env.mkdir()
    import os

    portable_py = portable_env / ("python.exe" if os.name == "nt" else "bin/python3.11")
    portable_py.parent.mkdir(parents=True, exist_ok=True)
    portable_py.write_bytes(b"py")
    assert mineru._python(RuntimeSettings(mineru_env_dir=str(portable_env))) == portable_py

    # 2. 验证模型导出跳过 .cache 并保留 models/mineru/... 结构及 .sha256
    model_dir = tmp_path / "models_src"
    onnx_dir = model_dir / "MinerU-4_models_onnx"
    (onnx_dir / "Table").mkdir(parents=True)
    (onnx_dir / "Table" / "unet.onnx").write_bytes(b"onnx-bytes")
    (onnx_dir / ".cache" / "hf").mkdir(parents=True)
    (onnx_dir / ".cache" / "hf" / "tmp.bin").write_bytes(b"should-skip")

    out_dir = tmp_path / "dist"
    (bundle_zip,) = manage_models.export_model_bundle(
        bundle="basic", model_dir=model_dir, output_dir=out_dir, archive_format="zip"
    )
    assert bundle_zip.is_file()
    assert bundle_zip.with_name(bundle_zip.name + ".sha256").is_file()
    with zipfile.ZipFile(bundle_zip) as zf:
        names = zf.namelist()
    assert names == ["models/mineru/MinerU-4_models_onnx/Table/unet.onnx"]


def test_resolve_upgrade_chain_hardware_aware(monkeypatch):
    rt_onnx_only = {"available_tiers": ["flash", "basic"]}
    rt_with_vlm = {"available_tiers": ["flash", "basic", "standard", "advanced"]}

    # 1. 无 VLM 权重时，auto/standard/advanced 均安全止步于 basic
    assert mineru.resolve_upgrade_chain("flash", "auto", rt_onnx_only) == ["basic"]
    assert mineru.resolve_upgrade_chain("flash", "standard", rt_onnx_only) == ["basic"]
    assert mineru.resolve_upgrade_chain("basic", "auto", rt_onnx_only) == []
    assert mineru.resolve_upgrade_chain("flash", "off", rt_with_vlm) == []

    # 2. 有本地 VLM 但纯 CPU 时，auto 止步于 basic
    monkeypatch.setattr(
        mineru,
        "probe_hardware",
        lambda *a, **kw: {
            "available": True,
            "recommended_tiers": ["flash", "basic"],
            "onnx": {"selected_device": {"device": "cpu"}},
        },
    )
    assert mineru.resolve_upgrade_chain("flash", "auto", rt_with_vlm) == ["basic"]
    # 手动显式指定 standard/advanced 时仍尊重用户选择
    assert mineru.resolve_upgrade_chain("flash", "standard", rt_with_vlm) == ["basic", "standard"]
    assert mineru.resolve_upgrade_chain("flash", "advanced", rt_with_vlm) == [
        "basic",
        "standard",
        "advanced",
    ]

    # 3. 独显加速且本地 VLM 就绪时，auto 自动级联至 standard
    monkeypatch.setattr(
        mineru,
        "probe_hardware",
        lambda *a, **kw: {
            "available": True,
            "recommended_tiers": ["flash", "basic", "standard", "advanced"],
            "onnx": {"selected_device": {"device": "gpu", "backend": "dml"}},
        },
    )
    assert mineru.resolve_upgrade_chain("flash", "auto", rt_with_vlm) == ["basic", "standard"]
    assert mineru.resolve_upgrade_chain("basic", "auto", rt_with_vlm) == ["standard"]


def test_smart_tier_upgrade_cascading_and_vlm_safe_fallback(project, monkeypatch):
    """验证 flash -> basic -> standard 级联按页升档、off 关闭及 VLM 异常安全回退。"""
    runtime_vlm = {
        "mineru": "4.4.6",
        "manifest_sha256": "upgrade-demo",
        "available_tiers": ["flash", "basic", "standard", "advanced"],
    }
    monkeypatch.setattr(mineru, "verify_runtime", lambda *a, **kw: runtime_vlm)
    monkeypatch.setattr(
        mineru,
        "probe_hardware",
        lambda *a, **kw: {
            "available": True,
            "recommended_tiers": ["flash", "basic", "standard"],
            "onnx": {"selected_device": {"device": "gpu", "backend": "dml"}},
        },
    )

    calls: list[tuple[str, list[int]]] = []
    fail_standard = {"enabled": False}

    def fake_parse(**kw):
        kw["check_active"]()
        tier = kw["tier"]
        pages = list(kw["pages"])
        calls.append((tier, pages))
        if tier == "standard" and fail_standard["enabled"]:
            raise mineru.MineruParseError("simulated vulkan device lost")
        out = []
        for pno in pages:
            if pno == 1:
                out.append(_page(1, _block(TEXT)))
            elif pno == 2:
                if tier == "flash":
                    out.append(
                        _page(
                            2,
                            _block("单价\t120万元", kind="table_body", table_grid_review=True),
                        )
                    )
                else:
                    out.append(
                        _page(
                            2,
                            _block(
                                "单价\t120万元",
                                kind="table_body",
                                html="<table><tr><td>单价</td><td>120万元</td></tr></table>",
                                table_cells=[
                                    {"row": 1, "column": 1, "rowspan": 1, "colspan": 1, "start": 0, "end": 2},
                                    {"row": 1, "column": 2, "rowspan": 1, "colspan": 1, "start": 3, "end": 8},
                                ],
                            ),
                        )
                    )
            else:
                if tier in {"flash", "basic"}:
                    out.append(
                        _page(
                            3,
                            _block("合价\t500万元", kind="table_body", table_grid_review=True),
                        )
                    )
                else:
                    out.append(
                        _page(
                            3,
                            _block(
                                "合价\t500万元",
                                kind="table_body",
                                html="<table><tr><td>合价</td><td>500万元</td></tr></table>",
                                table_cells=[
                                    {"row": 1, "column": 1, "rowspan": 1, "colspan": 1, "start": 0, "end": 2},
                                    {"row": 1, "column": 2, "rowspan": 1, "colspan": 1, "start": 3, "end": 8},
                                ],
                            ),
                        )
                    )
        return mineru.MineruParseResult(pages=out, runtime={"device": "gpu", "provider": "dml"})

    monkeypatch.setattr(mineru, "parse_document", fake_parse)
    data = _pdf("p1", "p2", "p3")
    body = _similarity(project, data=data, pages="1-3")
    body["overrides"] = {"ocr": {"engine": "mineru", "enabled": True, "smart_tier_upgrade": "auto"}}

    _, summary, _, _ = _run(project, body)
    assert summary["coverage"] == "COMPLETE"
    assert summary["fully_checked_units"] == 6
    assert summary["actual_backend"]["upgraded_pages_by_tier"] == {"basic": 2, "standard": 2}
    assert summary["actual_backend"]["table_upgraded_pages"] == 4
    # 同文件复用的两份输入，仅第 1 份解析（第 2 份命中缓存）：flash [1,2,3] -> basic [2,3] -> standard [3]
    assert calls == [("flash", [1, 2, 3]), ("basic", [2, 3]), ("standard", [3])]

    # 关闭升档时不应触发 basic 或 standard
    calls.clear()
    body_off = dict(
        body, overrides={"ocr": {"engine": "mineru", "enabled": True, "smart_tier_upgrade": "off"}}
    )
    _, summary_off, _, _ = _run(project, body_off)
    assert calls == [("flash", [1, 2, 3])]
    assert summary_off["coverage"] == "PARTIAL"

    # Standard VLM 异常时应安全降级保留 basic 结果，不导致整份任务失败
    calls.clear()
    fail_standard["enabled"] = True
    body_fb = dict(
        body,
        overrides={
            "ocr": {
                "engine": "mineru",
                "enabled": True,
                "smart_tier_upgrade": "standard",
                "vlm_upgrade_max_pages": 5,
            }
        },
    )
    _, summary_fb, _, _ = _run(project, body_fb)
    assert summary_fb["coverage"] == "PARTIAL"
    assert summary_fb["actual_backend"]["upgraded_pages_by_tier"] == {"basic": 2}
    assert any("standard_fallback" in w for w in summary_fb["actual_backend"]["upgrade_warnings"])
