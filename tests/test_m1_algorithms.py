"""M1 algorithmic acceptance tests: A04, A05, A06, image/TIFF & TXT/CSV adapters."""

from __future__ import annotations

from pathlib import Path

import numpy as np
import pytest
from PIL import Image

from backend.adapters import mineru_adapter as mineru
from backend.adapters.image_adapter import load_image_frames
from backend.adapters.text_adapter import load_text_document
from backend.pipeline.diff import (
    PageTextUnit,
    build_plain_stitched_document,
    diff_stitched_documents,
)
from backend.pipeline.fields import compare_critical_fields, extract_critical_fields
from backend.pipeline.geometry import Utf16Index, codepoint_span_to_utf16, slice_by_utf16
from backend.pipeline.metrics import (
    compute_similarity_metrics,
    count_unique_diff_events,
    determine_outcome_and_coverage,
)
from backend.pipeline.similarity import (
    SimilarityDocInput,
    find_template_excluded_intervals,
    run_similarity_analysis,
)
from backend.pipeline.visual import has_visible_content


def test_visible_content_ignores_sparse_scan_noise():
    image = np.full((1600, 1200, 3), 255, dtype=np.uint8)
    image[::300, ::300] = 0
    assert not has_visible_content(image)
    image[120:125, 100:450, 1] = 215
    assert has_visible_content(image)


@pytest.mark.parametrize("raw", ["1\n8.7", "18. \r\n 7", "18\n.7", "18.70"])
def test_score_preserves_numeric_offsets_and_ignores_unrelated_rows(raw):
    text = f"得分为 {raw} 分。"
    (score,) = extract_critical_fields(text)
    assert score.field_type == "score" and score.canonical_value == "18.7"
    assert text[score.char_start:score.char_end] == score.raw_text == raw
    (diff,) = compare_critical_fields(text, "得分为18.700分。")
    assert diff.format_only
    other = extract_critical_fields("序号1\n8.7元。预计1\n2分钟。项目最高得1\n\n8.7分。")
    assert not any(f.field_type == "score" for f in other)
    assert other[0].raw_text == "8.7元"


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("12万元", "120000"),
        ("人民币 12.50 万元整", "125000"),
        ("￥1,200.5 千元", "1200500"),
        ("-0.25亿元", "-25000000"),
        ("12 万 元", "120000"),
        ("12万\n元", "120000"),
        ("3　百元整", "300"),
        ("0万元", "0"),
        ("零元整", "0"),
        ("十万元", "100000"),
        ("壹拾贰万元整", "120000"),
        ("壹拾贰元叁角伍分", "12.35"),
        ("零元伍角整", "0.5"),
        ("壹元零伍分", "1.05"),
        ("叁元伍分", "3.05"),
        ("贰万元\n陆角\r\n贰分", "20000.62"),
        ("壹\r\n拾贰万元叁角伍分", "120000.35"),
        ("壹万贰仟\n叁佰肆拾伍元", "12345"),
        ("壹万贰仟叁 拾伍元", "12035"),
    ],
)
def test_amount_preserves_number_and_unit(raw, expected):
    text = f"𠀀报价为{raw}。"
    (amount,) = extract_critical_fields(text)
    assert (amount.field_type, amount.unit_or_currency) == ("amount", "CNY")
    assert amount.canonical_value == expected
    assert text[amount.char_start : amount.char_end] == amount.raw_text == raw


def test_amount_unit_alone_never_replaces_a_bid_with_zero():
    assert not extract_critical_fields("单位（万元）、千元、亿元、百元、万 元")
    assert not extract_critical_fields("12\t万元\n13\n\n亿元")
    (difference,) = compare_critical_fields("报价为12万元", "报价为15万元")
    assert not difference.format_only
    assert (difference.old_field.raw_text, difference.new_field.raw_text) == ("12万元", "15万元")
    (same_value,) = compare_critical_fields("12万元", "120,000元")
    assert same_value.format_only


def test_amount_excludes_section_numbers_years_and_codes():
    """条款编号（1.1、10.2、3.1.2）、年份（2017年/2025）、文号及非货币量词不得误判为金额。"""
    noise = (
        "1.1 总则 1.2 适用范围 10.3 评分细则 3.1.2 资格要求\n"
        "十一、投标费用\n11.1 投标人应自行承担全部费用。\n"
        "九、付款与费用\n9.1 合同签订后付款。\n"
        "2017年度预算通知，2018年及2025年执行，文号〔2011〕300号，\n"
        "项目编号 TC1509264，GB/T 2024，联系电话 010-62781234，\n"
        "从业人员 1000 人以下，面积 2000 平方米，限期 30 天。"
    )
    assert [f for f in extract_critical_fields(noise) if f.field_type == "amount"] == []

    real = "项目预算：50000，单价：1250.00，合同价 120,000.00，另付人民币 8.5 万元。"
    amounts = [f for f in extract_critical_fields(real) if f.field_type == "amount"]
    assert [(a.raw_text, a.canonical_value) for a in amounts] == [
        ("50000", "50000"),
        ("1250.00", "1250"),
        ("120,000.00", "120000"),
        ("人民币 8.5 万元", "85000"),
    ]


def test_chinese_amount_keeps_fen_changes_and_excludes_minutes():
    (change,) = compare_critical_fields("壹拾贰元叁角伍分", "壹拾贰元叁角陆分")
    assert not change.format_only
    assert (change.old_field.canonical_value, change.new_field.canonical_value) == (
        "12.35",
        "12.36",
    )
    (same,) = compare_critical_fields("壹拾贰元叁角伍分", "12.35元")
    assert same.format_only
    for text in ("一元三分钟", "一元三分之一", "一元\t伍角", "一元\n\n伍角"):
        (amount,) = extract_critical_fields(text)
        assert amount.raw_text == "一元"
    for prefix in ("壹万\t", "壹万\n\n", "壹\n", "一万\n"):
        (amount,) = extract_critical_fields(prefix + "贰元")
        assert amount.raw_text == "贰元"


def test_template_exclusion_maps_layout_whitespace_and_preserves_variables():
    first = "申请人须在验收结束后\n及时提交下列文件。"
    last = "交付日期以双方签字盖章的记录为准。"
    text = "𠀀" + first + "123.4元" + last + "末"
    phrase = first.replace("\n", "")
    assert find_template_excluded_intervals(text, exclude_phrases=[phrase]) == [(1, 1 + len(first))]
    spans = find_template_excluded_intervals(text, template_texts=[phrase + "___" + last])
    assert [text[s:e] for s, e in spans] == [first, last]
    assert find_template_excluded_intervals("编号1 2，A B", exclude_phrases=["12", "AB"]) == []
    assert find_template_excluded_intervals("甲，乙", exclude_phrases=["甲乙"]) == []


def test_parenthesized_scores_are_not_money_or_minutes():
    fields = extract_critical_fields("材料项（\n19.0分）与技术项 (18.7 分)，用时（10分钟）。")
    assert [(f.field_type, f.canonical_value) for f in fields] == [("score", "19"), ("score", "18.7")]
    assert not extract_critical_fields("预计1\n2分钟。")
    assert extract_critical_fields("最高得分为1\n00分。")[0].canonical_value == "100"


def test_utf16_index_tracks_each_document_and_end_boundary():
    raw = "𠀀第一条😀另附附件。"
    doc = build_plain_stitched_document([PageTextUnit(3, raw)])
    assert doc.utf16 is doc.utf16
    for start in range(len(raw) + 1):
        for end in range(start, len(raw) + 1):
            span = doc.utf16.span(start, end)
            assert span == codepoint_span_to_utf16(raw, start, end)
            assert slice_by_utf16(raw, *span) == raw[start:end]
    for start, end in [(-1, 1), (1, 0), (0, len(raw) + 1)]:
        with pytest.raises(IndexError):
            doc.utf16.span(start, end)
    assert Utf16Index("").span(0, 0) == (0, 0)
    body = "附加公用文字用于核验多个文档之间的定位准确性和坐标偏移问题。"
    docs = [SimilarityDocInput(str(i), prefix + body) for i, prefix in enumerate(["😀甲", "乙", "𠀀𠀀丙"])]
    results = run_similarity_analysis(docs)
    assert len(results.pairs) == 3
    for pair in results.pairs:
        (m,) = pair.matches
        assert slice_by_utf16(docs[int(pair.doc_a_id)].text, *m.utf16_a) == body
        assert slice_by_utf16(docs[int(pair.doc_b_id)].text, *m.utf16_b) == body


def test_high_frequency_candidates_cover_tail_and_count_real_omissions():
    docs = [SimilarityDocInput("a", "甲"), SimilarityDocInput("b", "甲" * 11)]
    for left, right in [docs, docs[::-1]]:
        (pair,) = run_similarity_analysis(
            [left, right], cjk_k=1, winnow_window=1, min_match_chars=1, max_postings_per_fp=4,
        ).pairs
        assert pair.truncated_postings == 7
        assert {max(m.a_start, m.b_start) for m in pair.matches} == {0, 3, 6, 10}
        assert pair.metrics_after_deduction == pair.metrics_before_deduction
    docs = [SimilarityDocInput("a", "甲" * 7), SimilarityDocInput("b", "甲" * 7)]
    (pair,) = run_similarity_analysis(
        docs, cjk_k=1, winnow_window=1, min_match_chars=1, max_postings_per_fp=10,
    ).pairs
    assert pair.truncated_postings == 49 - 9


def test_a04_move_with_internal_edit_critical_fields_and_ambiguity() -> None:
    """A04: Moved clause 5%->8%, 1.25%->125%, ambiguous duplicate block, and non-double-counted edits."""
    doc_a = build_plain_stitched_document(
        [
            PageTextUnit(
                1,
                "\n".join(
                    [
                        "第一条 合同价款为人民币 120,000.00 元整。",
                        "第二条 违约责任：违约金为合同金额的 5%，违约方应当在七日内支付。",
                        "第三条 税率约定：适用综合服务税率为 1.25%，期末统一结算。",
                        "第四条 通用说明：双方应妥善保管技术资料。",
                        "第五条 通用说明：双方应妥善保管技术资料。",
                        "第六条 转包约束：未经同意，乙方不得转包。",
                    ]
                ),
            )
        ]
    )
    doc_b = build_plain_stitched_document(
        [
            PageTextUnit(
                1,
                "\n".join(
                    [
                        "第一条 合同价款为人民币 120,000.00 元整。",
                        "第三条 税率约定：适用综合服务税率为 125%，期未统一结算。",
                        "第六条 转包约束：未经同意，乙方可以转包。",
                        "第七条 通用说明：双方应妥善保管技术资料。",
                        "第八条 通用说明：双方应妥善保管技术资料。",
                        "第九条 违约责任：违约金为合同金额的 8%，违约方应当在七日内支付。",
                    ]
                ),
            )
        ]
    )

    res = diff_stitched_documents(doc_a, doc_b, detect_moves=True, diff_inside_moves=True)
    by_type = {}
    for ev in res.evidence:
        by_type.setdefault(ev.evidence_type, []).append(ev)

    # 1. Clause 2 moved to Clause 9 AND modified 5% -> 8% inside the move (§3.5)
    moves = by_type.get("DIFF_MOVE", [])
    assert len(moves) == 1
    move_ev = moves[0]
    assert "5%" in (move_ev.old_text or "") and "8%" in (move_ev.new_text or "")

    child_mods = [e for e in by_type.get("DIFF_MOD", []) if e.parent_evidence_id == move_ev.evidence_id]
    assert len(child_mods) == 1
    move_field_diffs = [
        e for e in by_type.get("FIELD_DIFF", []) if e.parent_evidence_id == child_mods[0].evidence_id
    ]
    assert any(f.field_name == "percentage" and f.old_text == "5%" and f.new_text == "8%" for f in move_field_diffs)
    # Field diff shares event_id with parent DIFF_MOD so unique DIFF_MOD count is NOT inflated (§3.6)
    assert all(f.event_id == child_mods[0].event_id for f in move_field_diffs)

    # 2. 1.25% -> 125%, 期末 -> 期未, 不得 -> 可以 all captured in critical_fields
    all_fields = by_type.get("FIELD_DIFF", [])
    assert any(f.field_name == "percentage" and f.old_text == "1.25%" and f.new_text == "125%" for f in all_fields)
    assert any(f.field_name == "confusable" and f.old_text == "期末" and f.new_text == "期未" for f in all_fields)
    assert any(f.field_name == "negation" and f.old_text == "不得" and f.new_text == "可以" for f in all_fields)

    # 3. Repeated identical blocks (Clause 4/5 vs Clause 7/8) have ambiguous move ties -> NOT forced into false move!
    assert res.ambiguous_move_count >= 2
    assert len(by_type.get("DIFF_DEL", [])) >= 2
    assert len(by_type.get("DIFF_ADD", [])) >= 2

    # 4. Unique event counting does not double-count multi-tagged edits
    counts = count_unique_diff_events([e.to_dict() for e in res.evidence])
    assert counts["DIFF_MOVE"] == 1
    assert counts["DIFF_MOD"] == 3  # Clause 3, Clause 6, and internal edit inside moved Clause 2


def test_a04_cross_format_docx_vs_multipage_pdf_header_footer_stitching() -> None:
    """A04: MinerU separates header/footer/page_number and provides cross-page continuation joins."""
    docx_like = build_plain_stitched_document(
        [
            PageTextUnit(
                1,
                "\n".join(
                    [
                        "第一条 本协议规定双方在离线系统交付过程中的全部技术责任与验收义务。",
                        "第二条 乙方应在验收合格后向甲方提供完整源代码与离线安装包，且不得包含任何联网组件。",
                    ]
                ),
            )
        ]
    )

    def blk(text: str, kind: str = "text", index: int = 0, **extra):
        return {
            "text": text, "type": kind, "root": kind, "index": index,
            "path": [], "bbox": [0.1, 0.2, 0.9, 0.3], "continues_prev": False, **extra,
        }

    pdf_multipage, uncertain = mineru.build_document(
        [
            {
                "page": 1, "display_width": 600, "display_height": 800,
                "blocks": [
                    blk("星河数字科技 · 保密合同", "header", 0),
                    blk("第一条 本协议规定双方在离线系统交付过程中的全部技术责任与验收义务。", "text", 1),
                    blk("第二条 乙方应在验收合格后向甲方提供完整源代码与离线安装包，", "text", 2),
                    blk("第 1 页 / 共 2 页", "page_number", 3),
                    blk("机密文件 · 禁止外传", "footer", 4),
                ],
            },
            {
                "page": 2, "display_width": 600, "display_height": 800,
                "blocks": [
                    blk("星河数字科技 · 保密合同", "header", 0),
                    blk(
                        "且不得包含任何联网组件。", "text", 1,
                        continues_prev=True, join={"prev": [1, 2], "trim": False, "separator": ""},
                    ),
                    blk("第 2 页 / 共 2 页", "page_number", 2),
                    blk("机密文件 · 禁止外传", "footer", 3),
                ],
            },
        ],
        separate_hf=True,
        is_pdf=True,
    )

    assert not uncertain
    assert len(pdf_multipage.header_footer_items) == 6  # 2 headers + 2 footers + 2 page numbers
    res = diff_stitched_documents(docx_like, pdf_multipage)
    body_diffs = [e for e in res.evidence if e.channel == "text"]
    hf_diffs = [e for e in res.evidence if e.channel == "header_footer"]
    assert body_diffs == []
    assert len(hf_diffs) == 1


def test_a05_bidding_shared_cluster_and_template_deduction_preserving_slots() -> None:
    """A05: 3 of 4 bidding docs share abnormal content + template excluded while filled-in variables survive."""
    template = (
        "招标文件通用响应条款：投标人承诺严格遵守中华人民共和国招标投标法相关规定，"
        "并在规定期限内完成全部工程交付与质量验收工作。"
    )
    abnormal_shared = (
        "特别异常补充说明：本项目核心算法模块采用自研双引擎离线校对框架并由同一秘密技术团队驻场实施。"
    )

    docs = [
        SimilarityDocInput(doc_id="tmpl", role="exclude", text=template),
        SimilarityDocInput(
            doc_id="bid_1",
            role="target",
            text=f"{template}\n报价公司：甲公司，总报价 880,000.00 元。\n{abnormal_shared}",
        ),
        SimilarityDocInput(
            doc_id="bid_2",
            role="target",
            text=f"{template}\n报价公司：乙公司，总报价 880,000.00 元。\n{abnormal_shared}",
        ),
        SimilarityDocInput(
            doc_id="bid_3",
            role="target",
            text=f"{template}\n报价公司：丙公司，总报价 910,000.00 元。\n{abnormal_shared}",
        ),
        SimilarityDocInput(
            doc_id="bid_4",
            role="target",
            text=f"{template}\n报价公司：丁公司，总报价 750,000.00 元。\n独立技术方案：采用标准国产桌面巡检流程完成全部交付。",
        ),
    ]

    res = run_similarity_analysis(docs, compare_mode="all_to_all", template_exclusion=True, min_match_chars=20)
    # 4 target docs -> N(N-1)/2 = 6 pairs (exclude doc MUST NOT enter pair count!)
    assert len(res.pairs) == 6
    # Shared cluster group finds bid_1, bid_2, bid_3
    assert any(set(g.doc_ids) == {"bid_1", "bid_2", "bid_3"} for g in res.shared_groups)

    pair_1_2 = next(p for p in res.pairs if {p.doc_a_id, p.doc_b_id} == {"bid_1", "bid_2"})
    pair_1_4 = next(p for p in res.pairs if {p.doc_a_id, p.doc_b_id} == {"bid_1", "bid_4"})

    # Template deducted from effective ranges, yet bid_1 vs bid_2 still matches abnormal_shared
    assert len(pair_1_2.template_excluded_a) >= 1
    assert any("特别异常补充说明" in m.text_a for m in pair_1_2.matches)
    assert (pair_1_2.metrics_after_deduction.coverage_a or 0) > 0.5
    # bid_1 vs bid_4 only shared template -> after template deduction, zero matches!
    assert pair_1_4.matches == []
    assert pair_1_4.metrics_after_deduction.coverage_a == 0.0
    # Before deduction still shows the template overlap transparently (§3.4)
    assert (pair_1_4.metrics_before_deduction.coverage_a or 0) > 0.3


def test_a06_metrics_arithmetic_and_outcome_invariants() -> None:
    """A06: Exact §3.6 worked examples (overlap union, duplicate in B, all-template null, Jaccard, Top-K truncation)."""
    # 1. A=100 chars in B=1000 chars once, overlapping intervals [0,70) and [50,100) -> union 100
    m1 = compute_similarity_metrics(
        effective_ranges_a=[(0, 100)],
        effective_ranges_b=[(0, 1000)],
        matched_intervals_a=[(0, 70), (50, 100)],
        matched_intervals_b=[(100, 170), (150, 200)],
        shingles_a={"s1", "s2"},
        shingles_b={"s1", "s2", "s3", "s4"},
    )
    assert m1.coverage_a == 1.0
    assert m1.coverage_b == 0.1
    assert m1.short_text_containment == 1.0
    assert m1.shingle_jaccard == 0.5

    # 2. Appears twice in B -> B coverage 20%, A still 100% (never >100%)
    m2 = compute_similarity_metrics(
        effective_ranges_a=[(0, 100)],
        effective_ranges_b=[(0, 1000)],
        matched_intervals_a=[(0, 100), (0, 100)],
        matched_intervals_b=[(100, 200), (500, 600)],
        shingles_a=set(),
        shingles_b=set(),
    )
    assert m2.coverage_a == 1.0
    assert m2.coverage_b == 0.2
    assert m2.shingle_jaccard is None
    assert m2.null_reasons["shingle_jaccard"] == "BOTH_SHINGLE_SETS_EMPTY"

    # 3. All-template A -> effective_ranges_a = [] -> null coverage & null containment; empty vs non-empty Jaccard = 0.0
    m3 = compute_similarity_metrics(
        effective_ranges_a=[],
        effective_ranges_b=[(0, 500)],
        matched_intervals_a=[],
        matched_intervals_b=[],
        shingles_a=set(),
        shingles_b={"s1"},
    )
    assert m3.coverage_a is None
    assert m3.short_text_containment is None
    assert m3.shingle_jaccard == 0.0

    # 4. Top-K / posting truncation forbids NO_MATCH_FOUND -> INCONCLUSIVE (§1.2 & A06)
    cov, out = determine_outcome_and_coverage(
        mode="similarity",
        availability="FINAL",
        selected_units=10,
        fully_checked_units=10,
        has_verified_findings=False,
        gaps=[],
        has_conclusion_affecting_truncation=True,
    )
    assert cov == "PARTIAL"
    assert out == "INCONCLUSIVE"

    # 5. Verified change + partial gap -> CHANGES_FOUND + PARTIAL (§1.2)
    cov2, out2 = determine_outcome_and_coverage(
        mode="diff",
        availability="FINAL",
        selected_units=10,
        fully_checked_units=9,
        has_verified_findings=True,
        gaps=[{"channel": "visual", "reason": "REGISTRATION_UNCERTAIN"}],
    )
    assert cov2 == "PARTIAL"
    assert out2 == "CHANGES_FOUND"


def test_multipage_tiff_and_text_adapters(tmp_path: Path) -> None:
    # Multi-page TIFF (3 frames)
    tiff_path = tmp_path / "scan_3pages.tiff"
    f1 = Image.new("RGB", (200, 100), color=(255, 255, 255))
    f2 = Image.new("RGB", (200, 100), color=(240, 240, 240))
    f3 = Image.new("RGB", (200, 100), color=(230, 230, 230))
    f1.save(tiff_path, save_all=True, append_images=[f2, f3])

    img_doc = load_image_frames(tiff_path)
    assert img_doc.frame_count == 3
    assert img_doc.gaps == []
    assert [f.frame_index for f in img_doc.frames] == [1, 2, 3]

    # GB18030 TXT preserving CRLF
    gb_path = tmp_path / "gb18030.txt"
    gb_path.write_bytes("第一行金额120,000元\r\n第二行日期2026-12-18\r\n".encode("gb18030"))
    tdoc = load_text_document(gb_path)
    assert tdoc.encoding == "gb18030"
    assert tdoc.encoding_ambiguous is False
    assert len(tdoc.lines) == 2
    assert tdoc.lines[0].line_ending == "\r\n"

    # CSV with quoted newline & Chinese amounts
    csv_path = tmp_path / "quote.csv"
    csv_path.write_text('item,amount\n"系统\n交付","120,000.00"\n', encoding="utf-8", newline="\n")
    cdoc = load_text_document(csv_path)
    assert len(cdoc.csv_records) == 2
    assert cdoc.csv_records[1].fields == ["系统\n交付", "120,000.00"]

    # Chinese numeral amount format-only vs value change check
    fdiffs = compare_critical_fields("金额：壹拾贰万元", "金额：120,000元")
    assert len(fdiffs) == 1
    assert fdiffs[0].format_only is True
