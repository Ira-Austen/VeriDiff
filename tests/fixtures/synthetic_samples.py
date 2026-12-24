"""Deterministic synthetic counterexample fixtures for M0 & §9.2 regression testing.

100% synthetic, public-repo-safe materials (§7.4): no real contracts or private data.
"""

from __future__ import annotations

import io
from pathlib import Path

import numpy as np
from docx import Document
from docx.oxml import parse_xml
from PIL import Image, ImageDraw, ImageFont
from reportlab.lib.pagesizes import A4
from reportlab.lib.utils import ImageReader
from reportlab.pdfgen import canvas

W_NS = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"


def _load_font(size: int) -> ImageFont.FreeTypeFont | ImageFont.ImageFont:
    candidates = [
        Path("C:/Windows/Fonts/msyh.ttc"),
        Path("C:/Windows/Fonts/simhei.ttf"),
        Path("C:/Windows/Fonts/simsun.ttc"),
        Path("/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc"),
        Path("/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf"),
        Path("C:/Windows/Fonts/arial.ttf"),
    ]
    for path in candidates:
        if path.is_file():
            try:
                return ImageFont.truetype(str(path), size=size)
            except OSError:
                continue
    return ImageFont.load_default()


def has_cjk_font() -> bool:
    for path in (
        Path("C:/Windows/Fonts/msyh.ttc"),
        Path("C:/Windows/Fonts/simhei.ttf"),
        Path("/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc"),
    ):
        if path.is_file():
            return True
    return False


def make_contract_scan_image(
    *,
    amount: str = "120,000.00",
    sign_day: str = "18",
    permission_word: str = "不得",
    checked_box: bool = False,
    width: int = 1240,
    height: int = 1754,
) -> np.ndarray:
    """Generate a synthetic 19-line A4 @ 150 DPI scanned contract image (§4.1 & §9.2)."""
    img = Image.new("RGB", (width, height), color=(255, 255, 255))
    draw = ImageDraw.Draw(img)
    title_font = _load_font(38)
    body_font = _load_font(26)
    cjk = has_cjk_font()

    # Outer frame border
    draw.rectangle([(60, 60), (width - 60, height - 60)], outline=(40, 40, 40), width=2)

    if cjk:
        lines = [
            "技术服务采购合同（合成测试样本）",
            "合同编号：VD-2026-0001-SYNTH",
            "甲方：星河数字科技有限公司",
            "乙方：云帆软件工程有限公司",
            "第一条 服务范围：乙方应按本合同附件清单交付离线软件系统。",
            "第二条 交付周期：项目启动后四十五个工作日内完成现场验收。",
            f"第三条 合同价款：本合同应付总金额为人民币 {amount} 元整。",
            f"第四条 付款日期：甲方应于 2026 年 12 月 {sign_day} 日前支付首期款项。",
            f"第五条 转包约束：未经甲方书面同意，乙方 {permission_word} 将核心模块转包第三方。",
            "第六条 保密条款：双方对项目技术资料及数据承担永久保密义务。",
            "第七条 知识产权：定制开发成果的著作权归甲方单独所有。",
            "第八条 验收标准：须在离线环境下通过全部功能及安全基线测试。",
            "第九条 违约责任：任何一方违约应按合同总金额的 5% 支付违约金。",
            "第十条 售后服务：验收合格后提供十二个月免费缺陷修复支持。",
            "第十一条 不可抗力：因不可抗力导致延期的，受影响方应及时通知。",
            "第十二条 争议解决：双方协商不成的，提交合同签订地人民法院管辖。",
            "第十三条 生效条件：本合同一式两份，自双方盖章之日起生效。",
            "第十四条 附加选项：是否启用加速硬件插件（请勾选右侧方框）：",
            "签署栏：甲方代表 __________   乙方代表 __________",
        ]
    else:
        perm_en = "MUST NOT" if permission_word == "不得" else "MAY"
        lines = [
            "SYNTHETIC TECHNICAL SERVICE CONTRACT",
            "Contract ID: VD-2026-0001-SYNTH",
            "Party A: Xinghe Digital Tech Co., Ltd.",
            "Party B: Yunfan Software Engineering Co., Ltd.",
            "Clause 1 Scope: Party B delivers offline document verification software.",
            "Clause 2 Schedule: Acceptance within 45 business days of kickoff.",
            f"Clause 3 Contract Amount: Total payable amount is RMB {amount}.",
            f"Clause 4 Payment Date: Due on 2026-12-{sign_day} by wire transfer.",
            f"Clause 5 Subcontracting: Party B {perm_en} subcontract core modules.",
            "Clause 6 Confidentiality: Both parties keep all technical assets secret.",
            "Clause 7 IP Rights: Custom deliverables belong exclusively to Party A.",
            "Clause 8 Acceptance: Must pass offline verification baseline tests.",
            "Clause 9 Penalty: Breach penalty equals 5% of total contract value.",
            "Clause 10 Support: Twelve months of free defect remediation included.",
            "Clause 11 Force Majeure: Timely written notice is required upon delay.",
            "Clause 12 Jurisdiction: Disputes resolved at contract signing venue.",
            "Clause 13 Effectiveness: Executed in duplicate upon official sealing.",
            "Clause 14 Hardware Option: Enable optional accelerator plugin:",
            "Signatures: Party A __________   Party B __________",
        ]

    draw.text((120, 100), lines[0], fill=(15, 15, 15), font=title_font)
    y = 185
    for idx, line in enumerate(lines[1:], start=1):
        draw.text((100, y), line, fill=(20, 20, 20), font=body_font)
        if idx == 17:
            # Draw checkbox next to clause 14 (§9.2 checkbox counterexample)
            bx0, by0, bx1, by1 = 950, y + 2, 982, y + 34
            draw.rectangle([(bx0, by0), (bx1, by1)], outline=(10, 10, 10), width=3)
            if checked_box:
                draw.line([(bx0 + 4, by0 + 16), (bx0 + 13, by1 - 5)], fill=(10, 10, 10), width=4)
                draw.line([(bx0 + 13, by1 - 5), (bx1 - 4, by0 + 5)], fill=(10, 10, 10), width=4)
        y += 78

    return np.asarray(img, dtype=np.uint8)


def make_pure_electronic_pdf(pdf_path: Path) -> Path:
    """Pure electronic PDF with text + simple table ruling lines, zero images/annotations (§3.1)."""
    c = canvas.Canvas(str(pdf_path), pagesize=A4)
    _, h = A4
    c.setFont("Helvetica", 12)
    c.drawString(72, h - 72, "VeriDiff Synthetic Pure Electronic Document - Page 1")
    c.drawString(72, h - 100, "Contract ID: VD-ELEC-001 | Total Payable Amount: 120,000.00 RMB")
    c.drawString(72, h - 128, "All clauses below are native selectable vector text without raster images.")

    # Draw a simple 2x2 table with clean axis-aligned borders (must NOT trigger outlined-text false positive)
    c.setLineWidth(1.0)
    c.rect(72, h - 240, 450, 80, stroke=1, fill=0)
    c.line(72, h - 200, 522, h - 200)
    c.line(297, h - 240, 297, h - 160)
    c.drawString(82, h - 185, "Item: Offline Engine")
    c.drawString(307, h - 185, "Amount: 120,000.00")
    c.drawString(82, h - 225, "Status: Verified")
    c.drawString(307, h - 225, "Due: 2026-12-18")
    c.showPage()
    c.save()
    return pdf_path


def make_pricing_schedule(
    *, first_page_rows: int, amount: int, repeat_header: bool = False, omit_item: int | None = None
) -> bytes:
    """两页报价表，第 15 项在不同版本中落在不同物理页。"""
    stream = io.BytesIO()
    pdf = canvas.Canvas(stream, pagesize=A4)
    services = ("Installation", "Technical support", "Quality inspection", "Maintenance")
    rows = [["Item", "Service package", "Quantity", "Amount (CNY)"]]
    for item in range(1, 30):
        if item == omit_item:
            continue
        service = f"{services[item % 4]} - {item}"
        price = amount if item == 15 else 12000 + item * 300
        rows.append([str(item), service, str(item + 1), f"{price:,.2f}"])
    columns = [45, 115, 310, 400, 550]
    for number, items in enumerate((rows[:first_page_rows], rows[first_page_rows:]), 1):
        if number == 2 and repeat_header:
            items = [rows[0], *items]
        top = A4[1] - (65 if number == 1 else 38)
        if number == 1:
            pdf.setFont("Helvetica-Bold", 17)
            pdf.drawString(45, A4[1] - 43, "Service pricing schedule")
        step = (top - 45) / len(items)
        pdf.setStrokeColorRGB(0.28, 0.34, 0.41)
        pdf.setLineWidth(0.6)
        for x in columns:
            pdf.line(x, 45, x, top)
        for i, row in enumerate(items):
            y = top - step * i
            pdf.line(columns[0], y, columns[-1], y)
            pdf.setFont("Helvetica-Bold" if row[0] == "Item" else "Helvetica", 12)
            for x, value in zip(columns[:-1], row, strict=True):
                pdf.drawString(x + 12, y - step / 2 - 4, value)
        pdf.line(columns[0], 45, columns[-1], 45)
        pdf.setFont("Helvetica", 10)
        pdf.drawString(295, 21, str(number))
        pdf.showPage()
    pdf.save()
    return stream.getvalue()


def make_mixed_image_amount_pdf(pdf_path: Path, *, image_amount: str) -> Path:
    """Mixed PDF: >120 alphanumeric native chars (identical across versions) + raster amount image (§9.2)."""
    c = canvas.Canvas(str(pdf_path), pagesize=A4)
    _, h = A4
    c.setFont("Helvetica", 11)
    # >120 alphanumeric chars of identical native text layer
    native_lines = [
        "Contract Verification Schedule Reference Number VD2026MIXED001",
        "Standard Terms and Conditions Article 1 through Article 10 remain unchanged across revisions.",
        "Please verify the scanned payment voucher box embedded below for the exact settlement amount.",
    ]
    y = h - 80
    for line in native_lines:
        c.drawString(60, y, line)
        y -= 24

    # Render amount banner as a crisp raster image embedded on the page
    banner = Image.new("RGB", (600, 120), color=(255, 255, 255))
    draw = ImageDraw.Draw(banner)
    font = _load_font(44)
    draw.rectangle([(4, 4), (595, 115)], outline=(30, 30, 30), width=2)
    draw.text((28, 34), f"TOTAL: {image_amount}", fill=(0, 0, 0), font=font)
    buf = io.BytesIO()
    banner.save(buf, format="PNG")
    buf.seek(0)
    c.drawImage(ImageReader(buf), 72, h - 300, width=360, height=72)
    c.showPage()
    c.save()
    return pdf_path


def make_outlined_vector_text_pdf(pdf_path: Path) -> Path:
    """Synthetic PDF simulating outlined/curved vector text (文字转曲): 0 text objs, 0 images (§3.1)."""
    c = canvas.Canvas(str(pdf_path), pagesize=A4)
    _, h = A4
    c.setLineWidth(2.0)
    c.setStrokeColorRGB(0.05, 0.05, 0.05)

    # Draw 12 vector-stroked / Bezier glyph shapes forming readable "180000" + curved strokes
    # so PDFium sees dense non-table vector paths with zero FPDF_PAGEOBJ_TEXT objects
    base_x = 90.0
    base_y = h - 220.0
    glyph_w = 24.0
    glyph_h = 44.0

    # Draw dense Bezier glyph contours simulating outlined digits "1 8 0 0 0 0" (2 paths per digit -> 12+ paths)
    for i in range(6):
        gx = base_x + i * (glyph_w + 12.0)
        if i == 0:
            # Digit '1' with serif curve + vertical stem
            p1 = c.beginPath()
            p1.moveTo(gx + 12, base_y)
            p1.lineTo(gx + 12, base_y + glyph_h)
            p1.curveTo(gx + 8, base_y + glyph_h - 4, gx + 4, base_y + glyph_h - 8, gx + 2, base_y + glyph_h - 10)
            c.drawPath(p1, stroke=1, fill=0)
            p2 = c.beginPath()
            p2.moveTo(gx + 4, base_y)
            p2.curveTo(gx + 10, base_y + 1, gx + 16, base_y + 1, gx + 20, base_y)
            c.drawPath(p2, stroke=1, fill=0)
        elif i == 1:
            # Digit '8' as two stacked Bezier loops
            for offset_y in (0.0, glyph_h / 2.0):
                p = c.beginPath()
                cy = base_y + offset_y
                hh = glyph_h / 2.0
                p.moveTo(gx + glyph_w / 2, cy)
                p.curveTo(gx + glyph_w, cy, gx + glyph_w, cy + hh, gx + glyph_w / 2, cy + hh)
                p.curveTo(gx, cy + hh, gx, cy, gx + glyph_w / 2, cy)
                p.close()
                c.drawPath(p, stroke=1, fill=0)
        else:
            # Digit '0' as outer + inner Bezier contour (2 dense vector paths per glyph)
            for inset in (0.0, 2.5):
                p = c.beginPath()
                p.moveTo(gx + glyph_w / 2, base_y + inset)
                p.curveTo(
                    gx + glyph_w - inset,
                    base_y + inset,
                    gx + glyph_w - inset,
                    base_y + glyph_h - inset,
                    gx + glyph_w / 2,
                    base_y + glyph_h - inset,
                )
                p.curveTo(
                    gx + inset,
                    base_y + glyph_h - inset,
                    gx + inset,
                    base_y + inset,
                    gx + glyph_w / 2,
                    base_y + inset,
                )
                p.close()
                c.drawPath(p, stroke=1, fill=0)

    c.showPage()
    c.save()
    return pdf_path


def make_tracked_changes_docx(docx_path: Path) -> Path:
    """Synthetic DOCX reproducing §9.2 tracked changes + paragraph-mark merge + table row revision."""
    doc = Document()
    # Remove default empty paragraph if present
    body = doc.element.body
    for p in list(body.findall(f"{{{W_NS}}}p")):
        body.remove(p)

    # 1. §9.2 Counterexample #4:
    #    Normal paragraph.text -> "应付金额为元。"
    #    original view -> "应付金额为120000元。"
    #    accepted view -> "应付金额为180000元。"
    p1 = parse_xml(
        f"""
        <w:p xmlns:w="{W_NS}">
          <w:r><w:t>应付金额为</w:t></w:r>
          <w:del w:id="1" w:author="ReviewerA" w:date="2026-12-19T00:00:00Z">
            <w:r><w:delText>120000</w:delText></w:r>
          </w:del>
          <w:ins w:id="2" w:author="ReviewerA" w:date="2026-12-19T00:00:00Z">
            <w:r><w:t>180000</w:t></w:r>
          </w:ins>
          <w:r><w:t>元。</w:t></w:r>
        </w:p>
        """
    )
    body.append(p1)

    # 2. Deleted paragraph mark (合段): two paragraphs in original, merged into one in accepted (§3.1)
    p2 = parse_xml(
        f"""
        <w:p xmlns:w="{W_NS}">
          <w:pPr><w:rPr><w:del w:id="3" w:author="ReviewerA"/></w:rPr></w:pPr>
          <w:r><w:t>第一段正文，</w:t></w:r>
        </w:p>
        """
    )
    p3 = parse_xml(
        f"""
        <w:p xmlns:w="{W_NS}">
          <w:r><w:t>合并后的第二段。</w:t></w:r>
        </w:p>
        """
    )
    body.append(p2)
    body.append(p3)

    # 3. Table with deleted row and inserted row
    tbl = parse_xml(
        f"""
        <w:tbl xmlns:w="{W_NS}">
          <w:tr>
            <w:tc><w:p><w:r><w:t>条款</w:t></w:r></w:p></w:tc>
            <w:tc><w:p><w:r><w:t>比例</w:t></w:r></w:p></w:tc>
          </w:tr>
          <w:tr>
            <w:trPr><w:del w:id="4" w:author="ReviewerA"/></w:trPr>
            <w:tc><w:p><w:r><w:t>旧违约金</w:t></w:r></w:p></w:tc>
            <w:tc><w:p><w:r><w:t>5%</w:t></w:r></w:p></w:tc>
          </w:tr>
          <w:tr>
            <w:trPr><w:ins w:id="5" w:author="ReviewerA"/></w:trPr>
            <w:tc><w:p><w:r><w:t>新违约金</w:t></w:r></w:p></w:tc>
            <w:tc><w:p><w:r><w:t>8%</w:t></w:r></w:p></w:tc>
          </w:tr>
        </w:tbl>
        """
    )
    body.append(tbl)

    doc.save(str(docx_path))
    return docx_path
