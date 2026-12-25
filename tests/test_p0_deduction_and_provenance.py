"""Tests for domain-agnostic robust baseline deduction and document provenance clues."""

from __future__ import annotations

import io
import re
import zipfile
from pathlib import Path

import docx
from fastapi.testclient import TestClient
from PIL import Image, PngImagePlugin
from reportlab.pdfgen import canvas

from backend.main import create_app
from backend.pipeline.metadata import (
    DocumentMetadataRecord,
    analyze_metadata_clues,
    extract_document_metadata,
)
from backend.pipeline.similarity import find_template_excluded_intervals
from tests.test_m2a_delivery import _upload_folder_file


def _make_docx_bytes(
    paragraphs: list[str],
    *,
    author: str = "",
    last_modified_by: str = "",
    company: str = "",
    rsid_root: str = "",
    template: str = "",
    created: str = "",
) -> bytes:
    doc = docx.Document()
    for p in paragraphs:
        doc.add_paragraph(p)
    if author:
        doc.core_properties.author = author
    if last_modified_by:
        doc.core_properties.last_modified_by = last_modified_by
    buf = io.BytesIO()
    doc.save(buf)
    raw = buf.getvalue()

    if not any((company, rsid_root, template, created)):
        return raw

    out = io.BytesIO()
    with zipfile.ZipFile(io.BytesIO(raw), "r") as zin, zipfile.ZipFile(out, "w") as zout:
        has_app = False
        has_settings = False
        for item in zin.infolist():
            data = zin.read(item.filename)
            if item.filename == "docProps/core.xml" and created:
                text = data.decode("utf-8")
                if "<dcterms:created" in text:
                    text = re.sub(
                        r"<dcterms:created[^>]*>[^<]*</dcterms:created>",
                        f'<dcterms:created xsi:type="dcterms:W3CDTF">{created}</dcterms:created>',
                        text,
                    )
                data = text.encode("utf-8")
            elif item.filename == "docProps/app.xml":
                has_app = True
                text = data.decode("utf-8")
                if company:
                    if "<Company>" in text:
                        text = re.sub(r"<Company>[^<]*</Company>", f"<Company>{company}</Company>", text)
                    else:
                        text = text.replace("</Properties>", f"<Company>{company}</Company></Properties>")
                if template:
                    if "<Template>" in text:
                        text = re.sub(r"<Template>[^<]*</Template>", f"<Template>{template}</Template>", text)
                    else:
                        text = text.replace("</Properties>", f"<Template>{template}</Template></Properties>")
                data = text.encode("utf-8")
            elif item.filename == "word/settings.xml":
                has_settings = True
                text = data.decode("utf-8")
                if rsid_root:
                    if "rsidRoot" in text:
                        text = re.sub(
                            r'(<w:rsidRoot\s+w:val=")[^"]*(")',
                            rf"\g<1>{rsid_root}\g<2>",
                            text,
                        )
                    else:
                        text = text.replace(
                            "</w:settings>",
                            f'<w:rsids><w:rsidRoot w:val="{rsid_root}"/></w:rsids></w:settings>',
                        )
                data = text.encode("utf-8")
            zout.writestr(item, data)
        if not has_app and (company or template):
            parts = []
            if company:
                parts.append(f"<Company>{company}</Company>")
            if template:
                parts.append(f"<Template>{template}</Template>")
            zout.writestr(
                "docProps/app.xml",
                '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
                '<Properties xmlns="http://schemas.openxmlformats.org/officeDocument/2006/extended-properties">'
                + "".join(parts)
                + "</Properties>",
            )
        if not has_settings and rsid_root:
            zout.writestr(
                "word/settings.xml",
                '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
                '<w:settings xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
                f'<w:rsids><w:rsidRoot w:val="{rsid_root}"/></w:rsids></w:settings>',
            )
    return out.getvalue()


def _make_pdf_bytes(text: str, *, author: str = "", creator: str = "", title: str = "") -> bytes:
    buf = io.BytesIO()
    c = canvas.Canvas(buf)
    if author:
        c.setAuthor(author)
    if creator:
        c.setCreator(creator)
    if title:
        c.setTitle(title)
    c.drawString(72, 720, text)
    c.save()
    return buf.getvalue()


def test_template_deduction_handles_punctuation_width_and_single_char_ocr_noise():
    template = (
        "实验指导说明（必读）：所有学生须独立完成“数据结构与算法”课程实验，"
        "并在实验报告中详细记录测试环境、核心步骤与运行结果分析。"
    )
    # Full/half-width punctuation diffs + 1 single-char OCR substitution ("详"->"祥")
    scanned = (
        "实验指导说明(必读):所有学生须独立完成\"数据结构与算法\"课程实验,"
        "并在实验报告中祥细记录测试环境、核心步骤与运行结果分析。我的原创结论如下。"
    )
    spans = find_template_excluded_intervals(scanned, template_texts=[template])
    excluded_text = "".join(scanned[s:e] for s, e in spans)
    assert "实验指导说明(必读)" in excluded_text
    assert "运行结果分析。" in excluded_text
    assert "我的原创结论如下。" not in excluded_text


def test_template_deduction_never_bridges_digits_or_fill_in_blanks():
    template = "课程编号：CS101，实验总分：100分，提交要求：____，请按规定格式归档保存。"
    doc = "课程编号：CS102，实验总分：95分，提交要求：张三提交，请按规定格式归档保存。"
    spans = find_template_excluded_intervals(doc, template_texts=[template])
    excluded = "".join(doc[s:e] for s, e in spans)
    assert "102" not in excluded
    assert "95" not in excluded
    assert "张三提交" not in excluded


def test_metadata_extraction_for_docx_pdf_and_png(tmp_path: Path):
    docx_path = tmp_path / "report.docx"
    docx_path.write_bytes(
        _make_docx_bytes(
            ["实验正文内容"],
            author="Li Ming",
            last_modified_by="Wang Fang",
            company="OpenScience Lab",
            rsid_root="00A1B2C3",
            template="LabReport_v2.dotx",
            created="2026-05-01T09:30:00Z",
        )
    )
    dm = extract_document_metadata(docx_path, "docx")
    assert dm["author"] == "Li Ming"
    assert dm["last_modified_by"] == "Wang Fang"
    assert dm["company"] == "OpenScience Lab"
    assert dm["docx_rsid_root"] == "00A1B2C3"
    assert dm["template"] == "LabReport_v2.dotx"
    assert dm["created_at"] == "2026-05-01 09:30:00"

    pdf_path = tmp_path / "spec.pdf"
    pdf_path.write_bytes(_make_pdf_bytes("Technical Specification", author="Alice Chen", creator="XeLaTeX"))
    pm = extract_document_metadata(pdf_path, "pdf")
    assert pm["author"] == "Alice Chen"
    assert pm["creator_tool"] == "XeLaTeX"
    assert len(pm.get("created_at", "")) >= 19

    png_path = tmp_path / "scan.png"
    meta_png = PngImagePlugin.PngInfo()
    meta_png.add_text("Author", "Scanner Operator")
    meta_png.add_text("Software", "ScanUtility 3.1")
    Image.new("RGB", (32, 32), (240, 240, 240)).save(png_path, pnginfo=meta_png)
    im = extract_document_metadata(png_path, "png")
    assert im["author"] == "Scanner Operator"
    assert im["creator_tool"] == "ScanUtility 3.1"


def test_analyze_metadata_clues_filters_noise_and_respects_mode():
    records = [
        DocumentMetadataRecord(
            input_id="d1",
            role="target",
            detected_format="docx",
            metadata={
                "author": "Zhang San",
                "docx_rsid_root": "AABBCCDD",
                "last_modified_by": "Administrator",
                "company": "WPS Office",
            },
        ),
        DocumentMetadataRecord(
            input_id="d2",
            role="target",
            detected_format="docx",
            metadata={
                "author": "Zhang San",
                "docx_rsid_root": "AABBCCDD",
                "last_modified_by": "Administrator",
                "company": "WPS Office",
            },
        ),
        DocumentMetadataRecord(
            input_id="d3",
            role="target",
            detected_format="docx",
            metadata={
                "author": "Independent Author",
                "docx_rsid_root": "11223344",
            },
        ),
    ]
    clues = analyze_metadata_clues(records, compare_mode="all_to_all")
    by_type = {c["clue_type"]: c for c in clues}
    assert "SHARED_DOCX_RSID_ROOT" in by_type
    assert by_type["SHARED_DOCX_RSID_ROOT"]["doc_ids"] == ["d1", "d2"]
    assert by_type["SHARED_DOCX_RSID_ROOT"]["confidence"] == "high"
    assert by_type["SHARED_AUTHOR"]["confidence"] == "high"
    assert by_type["SHARED_LAST_MODIFIED_BY"]["confidence"] == "low"
    assert "SHARED_COMPANY" not in by_type  # WPS Office filtered as generic tool value

    # 1v1 version diff must not emit noisy shared provenance warnings
    assert analyze_metadata_clues(records[:2], compare_mode="pair_diff") == []


def test_end_to_end_non_bidding_general_deduction_provenance_and_redaction(tmp_path: Path):
    app = create_app(data_dir=tmp_path / "data")
    with TestClient(app) as client:
        proj = client.post("/api/v1/projects", json={"name": "Lab Reports Check"}).json()
        pid = proj["project_id"]

        template_body = (
            "计算机系统实验报告统一模板：本实验旨在掌握缓存一致性协议、流水线冲突检测与分支预测器的基本实现原理，"
            "请各小组在提交文档中完整说明实验设计思路、关键数据结构、性能基准测试结果以及误差来源分析。"
        )
        copied_answer = (
            "在本次实测中，我们采用两级自适应分支预测器并结合 64 项分支目标缓冲区，"
            "在 SPEC 整数测试集上将误预测率从 11.4% 降至 3.2%，整体 IPC 提升达到 18.6%。"
        )
        unique_answer = (
            "本小组重点实现了基于目录监听的 MESI 缓存一致性仿真器，针对四核共享总线场景下的写失效风暴进行了队列缓冲优化，"
            "实测总线事务冲突延迟下降了 24.5%。"
        )

        def _upload(name: str, payload: bytes, role: str) -> str:
            return _upload_folder_file(client, pid, name, payload, role=role)

        f_tmpl = _upload("lab_template.docx", _make_docx_bytes([template_body]), "exclude")
        f_a = _upload(
            "student_a.docx",
            _make_docx_bytes(
                [template_body, copied_answer],
                author="Chen Lei",
                rsid_root="00DE1234",
            ),
            "target",
        )
        f_b = _upload(
            "student_b.docx",
            _make_docx_bytes(
                [template_body.replace("基本实现原理", "基木实现原理"), copied_answer],
                author="Chen Lei",
                rsid_root="00DE1234",
            ),
            "target",
        )
        f_c = _upload(
            "student_c.docx",
            _make_docx_bytes(
                [template_body, unique_answer],
                author="Zhou Wei",
                rsid_root="00FF9988",
            ),
            "target",
        )

        job_resp = client.post(
            f"/api/v1/projects/{pid}/jobs",
            json={
                "compare_mode": "all_to_all",
                "profile_id": "general",
                "profile_version": 1,
                "required_channels": ["text"],
                "inputs": [
                    {"project_file_id": f_tmpl, "role": "exclude"},
                    {"project_file_id": f_a, "role": "target"},
                    {"project_file_id": f_b, "role": "target"},
                    {"project_file_id": f_c, "role": "target"},
                ],
                "execute_sync": True,
            },
        )
        assert job_resp.status_code == 202, job_resp.text
        assert job_resp.json()["status"] == "SUCCEEDED", job_resp.text
        rid = job_resp.json()["result_id"]

        summary = client.get(f"/api/v1/projects/{pid}/results/{rid}/summary").json()
        clue_types = {c["clue_type"] for c in summary["metadata_clues"]}
        assert "SHARED_DOCX_RSID_ROOT" in clue_types
        assert "SHARED_AUTHOR" in clue_types
        assert len(summary["input_metadata"]) == 3

        matrix = client.get(f"/api/v1/projects/{pid}/results/{rid}/matrix").json()["pairs"]
        by_names = {tuple(sorted((p["input_a_name"], p["input_b_name"]))): p for p in matrix}

        pair_ac = by_names[("student_a.docx", "student_c.docx")]
        # Before deducting the shared lab template, A & C overlap heavily; after deduction, net overlap drops to 0!
        assert pair_ac["metrics"]["before_deduction"]["coverage_a"] > 0.4
        assert pair_ac["metrics"]["after_deduction"]["coverage_a"] == 0.0
        assert pair_ac["metrics"]["template_excluded_chars_a"] > 60

        pair_ab = by_names[("student_a.docx", "student_b.docx")]
        # After deducting the shared lab template (even with 1-char OCR typo in B), A & B still have 100% overlap on copied_answer!
        assert pair_ab["metrics"]["after_deduction"]["coverage_a"] > 0.95
        assert pair_ab["metrics"]["template_excluded_chars_b"] > 60

        # Offline HTML export: revealed metadata shows clues & deduction comparison
        exp_full = client.post(
            f"/api/v1/projects/{pid}/results/{rid}/exports",
            json={"format": "html", "reveal_metadata": True},
        )
        assert exp_full.status_code == 202, exp_full.text
        html_full = client.get(
            f"/api/v1/projects/{pid}/exports/{exp_full.json()['export_id']}/download"
        ).text
        assert "SHARED_DOCX_RSID_ROOT" in html_full
        assert "Chen Lei" in html_full
        assert "template_excluded_chars_a" in html_full

        # Redacted export: metadata clues & author completely scrubbed
        exp_red = client.post(
            f"/api/v1/projects/{pid}/results/{rid}/exports",
            json={"format": "html", "reveal_metadata": False},
        )
        assert exp_red.status_code == 202, exp_red.text
        html_red = client.get(
            f"/api/v1/projects/{pid}/exports/{exp_red.json()['export_id']}/download"
        ).text
        assert "Chen Lei" not in html_red
        assert "00DE1234" not in html_red
