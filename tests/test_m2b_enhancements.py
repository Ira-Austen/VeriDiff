"""M2b acceptance tests: corpora revocation (A09), redline_docx (A10), OFD (A10), MNN/extensions (A14), visual overlay."""

from __future__ import annotations

import hashlib
import io
import zipfile
from pathlib import Path

import pytest
from docx import Document
from docx.oxml import parse_xml
from fastapi.testclient import TestClient

from backend.adapters import mineru_adapter as mineru
from backend.adapters.docx_adapter import W_NS, extract_docx_dual_views
from backend.adapters.ofd_adapter import inspect_ofd_audit
from backend.main import create_app
from backend.optional.extensions import (
    ExcludedLicenseModelError,
    MissingRequiredExtensionError,
    assert_model_allowed,
    validate_required_extensions,
)
from backend.report.redline_exporter import RedlineUnsupportedError, generate_redline_docx
from tests.fixtures.synthetic_samples import (
    make_mixed_image_amount_pdf,
    make_tracked_changes_docx,
)


def _upload(client: TestClient, pid: str, name: str, raw: bytes, role: str, user: str | None = None) -> str:
    headers = {"X-VeriDiff-User": user} if user else {}
    sha = hashlib.sha256(raw).hexdigest()
    sess = client.post(
        f"/api/v1/projects/{pid}/uploads",
        json={"filename": name, "total_bytes": len(raw), "chunk_size": max(len(raw), 1), "role": role, "expected_sha256": sha},
        headers=headers,
    )
    assert sess.status_code == 201
    uid = sess.json()["upload_id"]
    assert client.put(f"/api/v1/projects/{pid}/uploads/{uid}/chunks/0", content=raw, headers=headers).status_code == 200
    done = client.post(f"/api/v1/projects/{pid}/uploads/{uid}/complete", headers=headers)
    assert done.status_code == 201
    return str(done.json()["project_file_id"])


def _make_clean_docx(paragraphs: list[str]) -> bytes:
    doc = Document()
    for p in paragraphs:
        doc.add_paragraph(p)
    buf = io.BytesIO()
    doc.save(buf)
    return buf.getvalue()


def _make_synthetic_ofd(ofd_path: Path, *, include_missing_font: bool = True, include_seal: bool = True) -> Path:
    """Create a valid GB/T 33190 synthetic OFD ZIP archive for A10 verification."""
    ofd_xml = """<?xml version="1.0" encoding="UTF-8"?>
<ofd:OFD xmlns:ofd="http://www.ofdspec.org/2016" DocType="OFD" Version="1.1">
  <ofd:DocBody>
    <ofd:DocInfo><ofd:DocID>vd-ofd-001</ofd:DocID></ofd:DocInfo>
    <ofd:DocRoot>Doc_0/Document.xml</ofd:DocRoot>
    {sigs}
  </ofd:DocBody>
</ofd:OFD>
""".format(sigs="<ofd:Signatures>Doc_0/Signs/Signatures.xml</ofd:Signatures>" if include_seal else "")

    doc_xml = """<?xml version="1.0" encoding="UTF-8"?>
<ofd:Document xmlns:ofd="http://www.ofdspec.org/2016">
  <ofd:CommonData>
    <ofd:PublicRes>PublicRes.xml</ofd:PublicRes>
  </ofd:CommonData>
  <ofd:Pages>
    <ofd:Page ID="1" BaseLoc="Pages/Page_0/Content.xml"/>
  </ofd:Pages>
</ofd:Document>
"""

    pub_res = """<?xml version="1.0" encoding="UTF-8"?>
<ofd:Res xmlns:ofd="http://www.ofdspec.org/2016" BaseLoc="Res">
  <ofd:Fonts>
    <ofd:Font ID="10" FontName="SimSun" FamilyName="SimSun"/>
    {missing}
  </ofd:Fonts>
</ofd:Res>
""".format(
        missing='<ofd:Font ID="11" FontName="CustomGovFangSong"><ofd:FontFile>missing_font.ttf</ofd:FontFile></ofd:Font>'
        if include_missing_font
        else ""
    )

    page_xml = """<?xml version="1.0" encoding="UTF-8"?>
<ofd:Page xmlns:ofd="http://www.ofdspec.org/2016">
  <ofd:Content>
    <ofd:Layer ID="1">
      <ofd:TextObject ID="2" Font="10" Boundary="10 10 180 12">
        <ofd:TextCode X="0" Y="10">公文编号：VD-OFD-2026-001</ofd:TextCode>
      </ofd:TextObject>
      <ofd:TextObject ID="3" Font="{font2}" Boundary="10 30 180 12">
        <ofd:TextCode X="0" Y="10">批复金额：人民币 180,000.00 元整。</ofd:TextCode>
      </ofd:TextObject>
      <ofd:ImageObject ID="4" Boundary="120 80 40 40" ResourceID="99"/>
    </ofd:Layer>
  </ofd:Content>
</ofd:Page>
""".format(font2="11" if include_missing_font else "10")

    sigs_xml = """<?xml version="1.0" encoding="UTF-8"?>
<ofd:Signatures xmlns:ofd="http://www.ofdspec.org/2016">
  <ofd:Signature ID="s1" Type="Seal" BaseLoc="Sign_0/Signature.xml"/>
</ofd:Signatures>
"""
    with zipfile.ZipFile(ofd_path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("OFD.xml", ofd_xml)
        zf.writestr("Doc_0/Document.xml", doc_xml)
        zf.writestr("Doc_0/PublicRes.xml", pub_res)
        zf.writestr("Doc_0/Pages/Page_0/Content.xml", page_xml)
        if include_seal:
            zf.writestr("Doc_0/Signs/Signatures.xml", sigs_xml)
    return ofd_path


def test_a09_corpora_publish_search_and_revocation_blocks_old_results(tmp_path: Path) -> None:
    """A09 & §7.1: Historical corpus search + revoking version/member immediately blocks old results & downloads."""
    app = create_app(data_dir=tmp_path / "data")
    client = TestClient(app)

    # 1. Create source project with historical archive document
    src_pid = client.post("/api/v1/projects", json={"name": "Archive Source"}).json()["project_id"]
    hist_text = (
        "历史归档技术标书核心实施方案：系统采用完全离线单机架构与双引擎比对流程，"
        "确保在断网环境下完成全量合同文本与关键数值的严格逐项核查。"
    ).encode()
    src_fid = _upload(client, src_pid, "hist_bid_2025.txt", hist_text, "target")

    # 2. Create isolated corpus and publish frozen version 1
    corp = client.post("/api/v1/corpora", json={"name": "Tender History 2025"}).json()
    cid = corp["corpus_id"]
    ver = client.post(
        f"/api/v1/corpora/{cid}/versions",
        json={
            "source_project_id": src_pid,
            "project_file_ids": [src_fid],
            "source_license_ref": "ARCHIVE_APPROVAL_2026_01",
        },
        headers={"Idempotency-Key": "pub-cv-001"},
    )
    assert ver.status_code == 201
    cv_id = ver.json()["corpus_version_id"]
    assert ver.json()["status"] == "FROZEN"

    # 3. New project runs corpus_search against frozen corpus version
    search_pid = client.post("/api/v1/projects", json={"name": "Incoming Tender Check"}).json()["project_id"]
    incoming = (
        "本次投标文档摘录：系统采用完全离线单机架构与双引擎比对流程，"
        "确保在断网环境下完成全量合同文本与关键数值的严格逐项核查。报价 900,000.00 元。"
    ).encode()
    inc_fid = _upload(client, search_pid, "incoming_bid.txt", incoming, "target")

    job = client.post(
        f"/api/v1/projects/{search_pid}/jobs",
        json={
            "compare_mode": "corpus_search",
            "profile_id": "bidding",
            "profile_version": 1,
            "corpus_version_id": cv_id,
            "inputs": [{"project_file_id": inc_fid, "role": "target"}],
            "required_channels": ["text"],
            "execute_sync": True,
        },
    )
    assert job.status_code == 202
    rid = job.json()["result_id"]

    summary = client.get(f"/api/v1/projects/{search_pid}/results/{rid}/summary").json()
    assert summary["outcome"] == "MATCHES_FOUND"

    # Export JSON while corpus version is active
    exp = client.post(f"/api/v1/projects/{search_pid}/results/{rid}/exports", json={"format": "json"}).json()
    assert client.get(exp["download_url"]).status_code == 200

    # 4. Revoke corpus version -> IMMEDIATELY blocks reading old results, old exports, and new searches (§7.1)!
    assert client.delete(f"/api/v1/corpora/{cid}/versions/{cv_id}").status_code == 204
    assert client.get(f"/api/v1/projects/{search_pid}/results/{rid}/summary").status_code == 403
    assert client.get(f"/api/v1/projects/{search_pid}/results/{rid}/matrix").status_code == 403
    assert client.get(exp["download_url"]).status_code == 404  # Server-side export disabled upon revocation!
    new_search = client.post(
        f"/api/v1/projects/{search_pid}/jobs",
        json={
            "compare_mode": "corpus_search",
            "profile_id": "bidding",
            "profile_version": 1,
            "corpus_version_id": cv_id,
            "inputs": [{"project_file_id": inc_fid, "role": "target"}],
            "required_channels": ["text"],
        },
    )
    assert new_search.status_code == 403


def test_a10_redline_docx_roundtrip_and_unsupported_rejection(tmp_path: Path) -> None:
    """A10 & §6.3: redline_docx restores A on Reject All & B on Accept All; rejects unsupported structures (422)."""
    doc_a_bytes = _make_clean_docx(
        [
            "第一条 本合同应付总金额为人民币 120,000.00 元整。",
            "第二条 未经甲方书面同意，乙方不得将核心模块转包第三方。",
        ]
    )
    doc_b_bytes = _make_clean_docx(
        [
            "第一条 本合同应付总金额为人民币 130,000.00 元整。",
            "第二条 未经甲方书面同意，乙方可以将核心模块转包第三方。",
        ]
    )

    redline_bytes = generate_redline_docx(doc_a_bytes, doc_b_bytes, target_view="accepted", author="Auditor")
    out_path = tmp_path / "redline.docx"
    out_path.write_bytes(redline_bytes)

    # Dual-view readback simulates Word/WPS "Reject All" (original) and "Accept All" (accepted) (§6.3)
    dual = extract_docx_dual_views(out_path)
    assert dual.has_tracked_changes is True
    assert "120,000.00" in dual.original_text and "不得" in dual.original_text
    assert "130,000.00" in dual.accepted_text and "可以" in dual.accepted_text

    # Unresolved revisions in baseline A MUST raise REDLINE_UNSUPPORTED (§6.3)
    tracked_a = make_tracked_changes_docx(tmp_path / "tracked_base.docx").read_bytes()
    with pytest.raises(RedlineUnsupportedError):
        generate_redline_docx(tracked_a, doc_b_bytes)

    # Content control (<w:sdt>) inside modified paragraph MUST raise REDLINE_UNSUPPORTED (§6.3)
    doc_sdt = Document()
    body = doc_sdt.element.body
    for p in list(body.findall(f"{{{W_NS}}}p")):
        body.remove(p)
    body.append(
        parse_xml(
            f'<w:p xmlns:w="{W_NS}"><w:r><w:t>金额 120,000.00</w:t></w:r>'
            f'<w:sdt><w:sdtContent><w:r><w:t>控件</w:t></w:r></w:sdtContent></w:sdt></w:p>'
        )
    )
    sdt_buf = io.BytesIO()
    doc_sdt.save(sdt_buf)
    with pytest.raises(RedlineUnsupportedError):
        generate_redline_docx(sdt_buf.getvalue(), _make_clean_docx(["金额 130,000.00控件"]))

    # End-to-end HTTP API export format="redline_docx"
    app = create_app(data_dir=tmp_path / "api_data")
    client = TestClient(app)
    pid = client.post("/api/v1/projects", json={"name": "Redline API"}).json()["project_id"]
    fa = _upload(client, pid, "base.docx", doc_a_bytes, "reference")
    fb = _upload(client, pid, "new.docx", doc_b_bytes, "target")
    job = client.post(
        f"/api/v1/projects/{pid}/jobs",
        json={
            "compare_mode": "pair_diff",
            "profile_id": "contract_diff",
            "profile_version": 1,
            "inputs": [
                {"project_file_id": fa, "role": "reference"},
                {"project_file_id": fb, "role": "target"},
            ],
            "required_channels": ["text", "critical_fields"],
            "execute_sync": True,
        },
    ).json()
    rid = job["result_id"]
    exp = client.post(f"/api/v1/projects/{pid}/results/{rid}/exports", json={"format": "redline_docx"})
    assert exp.status_code == 202
    dl = client.get(exp.json()["download_url"])
    assert dl.status_code == 200
    assert len(dl.content) > 1000


def _stub_mineru_blocks(monkeypatch, text_by_bytes: dict[bytes, str]) -> None:
    monkeypatch.setattr(
        mineru, "verify_runtime", lambda *a, **kw: {"mineru": "4.4.6", "manifest_sha256": "stub"}
    )

    def parse(**kw):
        kw["check_active"]()
        raw = kw["pdf"].read_bytes() if kw.get("pdf") else b""
        text = text_by_bytes.get(raw, "stub text")
        return mineru.MineruParseResult(
            pages=[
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
                for pno in kw["pages"]
            ],
            runtime={},
        )

    monkeypatch.setattr(mineru, "parse_document", parse)


def test_a10_ofd_container_missing_font_seal_and_visual_overlay(tmp_path: Path, monkeypatch) -> None:
    """A10 + §3.2/§6.1: OFD container audit + MinerU OFD diff + persisted GET R/pairs/{pair_id}/visual overlay."""
    ofd_path = _make_synthetic_ofd(tmp_path / "official.ofd", include_missing_font=True, include_seal=True)
    res = inspect_ofd_audit(ofd_path)
    assert res.page_count == 1
    assert res.has_signatures is True
    assert "CustomGovFangSong" in res.missing_fonts
    assert any("OFD_MISSING_FONT_NEEDS_REVIEW" in g["reason"] for g in res.gaps)
    assert any("OFD_SIGNATURE_VALIDITY_NOT_VERIFIED" in g["reason"] for g in res.gaps)
    assert any("OFD_IMAGE_OBJECTS_REQUIRE_VISUAL_REVIEW" in g["reason"] for g in res.gaps)

    # Verify persisted visual overlay endpoint on a mixed PDF pair
    app = create_app(data_dir=tmp_path / "vis_data")
    client = TestClient(app)
    pid = client.post("/api/v1/projects", json={"name": "Visual Overlay"}).json()["project_id"]
    pdf_a = make_mixed_image_amount_pdf(tmp_path / "v_a.pdf", image_amount="120,000.00").read_bytes()
    pdf_b = make_mixed_image_amount_pdf(tmp_path / "v_b.pdf", image_amount="130,000.00").read_bytes()
    _stub_mineru_blocks(monkeypatch, {pdf_a: "TOTAL: 120,000.00", pdf_b: "TOTAL: 130,000.00"})
    fa = _upload(client, pid, "v_a.pdf", pdf_a, "reference")
    fb = _upload(client, pid, "v_b.pdf", pdf_b, "target")
    job = client.post(
        f"/api/v1/projects/{pid}/jobs",
        json={
            "compare_mode": "pair_diff",
            "profile_id": "contract_diff",
            "profile_version": 1,
            "inputs": [{"project_file_id": fa, "role": "reference"}, {"project_file_id": fb, "role": "target"}],
            "required_channels": ["text", "visual"],
            "execute_sync": True,
        },
    ).json()
    rid = job["result_id"]
    pair_id = client.get(f"/api/v1/projects/{pid}/results/{rid}/matrix").json()["pairs"][0]["pair_id"]

    # First fetch computes and persists artifact; second fetch hits persisted artifact cache (§3.2 & §6.1)
    v1 = client.get(f"/api/v1/projects/{pid}/results/{rid}/pairs/{pair_id}/visual?page_a=1&page_b=1")
    assert v1.status_code == 200
    d1 = v1.json()
    assert d1["cache_hit"] is False
    assert d1["changed_pixels"] > 0
    assert d1["overlay_data_uri"].startswith("data:image/png;base64,")

    v2 = client.get(f"/api/v1/projects/{pid}/results/{rid}/pairs/{pair_id}/visual?page_a=1&page_b=1")
    assert v2.status_code == 200
    assert v2.json()["cache_hit"] is True


def test_a14_extension_and_license_guards(tmp_path: Path) -> None:
    """A14 & §7.3: Excluded model license guard & missing required optional channel guard."""
    # 1. Excluded model license guard (§7.3) & missing required optional channel guard (§3.5)
    with pytest.raises(ExcludedLicenseModelError):
        assert_model_allowed("MobileCLIP2-S0")

    with pytest.raises(MissingRequiredExtensionError):
        validate_required_extensions(["text", "semantic"], models_root=tmp_path / "empty_models")

    # Also verify HTTP API rejects job upfront with 422 when unavailable optional channel is required
    app = create_app(data_dir=tmp_path / "ext_data")
    client = TestClient(app)
    pid = client.post("/api/v1/projects", json={"name": "Ext Gate"}).json()["project_id"]
    fid = _upload(client, pid, "a.txt", b"hello", "target")
    bad_job = client.post(
        f"/api/v1/projects/{pid}/jobs",
        json={
            "compare_mode": "all_to_all",
            "profile_id": "general",
            "profile_version": 1,
            "inputs": [{"project_file_id": fid, "role": "target"}],
            "required_channels": ["text", "semantic"],
        },
    )
    assert bad_job.status_code == 422
    assert bad_job.json()["detail"]["code"] == "MISSING_REQUIRED_EXTENSION"


def test_vue3_built_frontend_offline_serving_and_unit_preview(tmp_path: Path, monkeypatch) -> None:
    """Verify FastAPI serves built Vue 3 dist assets offline (zero CDN) and unit preview returns rendered PNG."""
    import re

    app = create_app(data_dir=tmp_path / "ui_data")
    client = TestClient(app)

    # 1. Root serves built Vue 3 index.html and static /assets/* bundles with zero external CDN URLs
    root = client.get("/")
    assert root.status_code == 200
    assert "VeriDiff" in root.text
    assert "http://" not in root.text and "https://" not in root.text

    asset_paths = re.findall(r'(?:src|href)="(/assets/[^"]+)"', root.text)
    assert len(asset_paths) >= 2
    for ap in asset_paths:
        resp = client.get(ap)
        assert resp.status_code == 200
        assert len(resp.content) > 100

    # 2. List endpoints + unit preview endpoint for VisualCurtainInspector
    pid = client.post("/api/v1/projects", json={"name": "UI Preview Project"}).json()["project_id"]
    assert any(p["project_id"] == pid for p in client.get("/api/v1/projects").json()["projects"])

    pdf_a = make_mixed_image_amount_pdf(tmp_path / "ui_a.pdf", image_amount="120,000.00").read_bytes()
    pdf_b = make_mixed_image_amount_pdf(tmp_path / "ui_b.pdf", image_amount="130,000.00").read_bytes()
    _stub_mineru_blocks(monkeypatch, {pdf_a: "TOTAL: 120,000.00", pdf_b: "TOTAL: 130,000.00"})
    fa = _upload(client, pid, "ui_a.pdf", pdf_a, "reference")
    fb = _upload(client, pid, "ui_b.pdf", pdf_b, "target")
    assert len(client.get(f"/api/v1/projects/{pid}/files").json()["files"]) == 2

    job = client.post(
        f"/api/v1/projects/{pid}/jobs",
        json={
            "compare_mode": "pair_diff",
            "profile_id": "contract_diff",
            "profile_version": 1,
            "inputs": [{"project_file_id": fa, "role": "reference"}, {"project_file_id": fb, "role": "target"}],
            "required_channels": ["text", "visual"],
            "execute_sync": True,
        },
    ).json()
    rid = job["result_id"]
    pair = client.get(f"/api/v1/projects/{pid}/results/{rid}/matrix").json()["pairs"][0]

    prev_a = client.get(
        f"/api/v1/projects/{pid}/results/{rid}/inputs/{pair['input_a_id']}/units/1/preview"
    )
    assert prev_a.status_code == 200
    pdata = prev_a.json()
    assert pdata["image_data_uri"].startswith("data:image/png;base64,")
    assert pdata["display_width"] > 0 and pdata["display_height"] > 0

