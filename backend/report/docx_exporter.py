"""Archival Word (.docx) evidence report generator built from frozen export snapshots (§6.3)."""

from __future__ import annotations

import base64
import io
from typing import Any

from docx import Document
from docx.shared import Inches

_KIND_LABELS = {
    "formula_changed": "仅公式变动",
    "mod": "数值修改",
    "add": "新增单元格",
    "del": "删除单元格",
    "row_add": "新增整行",
    "row_del": "删除整行",
}


def _embed_image_from_uri(doc: Document, caption: str, data_uri: str | None, *, width_in: float = 4.6) -> None:
    if not data_uri or "," not in data_uri:
        return
    b64 = data_uri.split(",", 1)[1]
    try:
        raw_img = base64.b64decode(b64)
        p_img = doc.add_paragraph(caption)
        p_img.add_run("\n").add_picture(io.BytesIO(raw_img), width=Inches(width_in))
    except (OSError, ValueError):
        doc.add_paragraph(f"[图片无法嵌入: {caption}]")


def render_docx_evidence_report(snapshot: dict[str, Any]) -> bytes:
    """Render formal offline archival Word (.docx) evidence report from frozen disclosure snapshot (§6.3)."""
    doc = Document()

    doc.add_heading("VeriDiff 离线文档核查证据报告", level=0)

    summary = snapshot.get("summary") or {}
    rstats = snapshot.get("review_stats") or {}

    # 1. Task & Result Metadata
    meta_tbl = doc.add_table(rows=0, cols=2)
    meta_tbl.style = "Table Grid"
    meta_rows = [
        ("结果版本 (result_id)", f"{snapshot['result_id']} (v{snapshot['result_version']})"),
        ("任务标识 (job_id)", str(snapshot["job_id"])),
        ("比对模式 / 预设 / 档位", f"{snapshot['compare_mode']} / {snapshot['profile_id']} / {snapshot['quality_tier']}"),
        ("结果状态 / 覆盖 / 结论", f"{snapshot['availability']} / {snapshot['coverage']} / {snapshot['outcome']}"),
        ("必检单元覆盖", f"{snapshot['fully_checked_units']} / {snapshot['selected_units']}"),
        (
            "人工审阅统计",
            (
                f"共 {rstats.get('total_evidence', 0)} 条 · 已确认 {rstats.get('confirmed', 0)} · "
                f"已忽略 {rstats.get('ignored', 0)} · 待核 {rstats.get('pending', 0)}（截止序号 #{snapshot['review_cutoff_seq']}）"
            ),
        ),
        ("实际执行后端", str(snapshot.get("actual_backend") or {})),
        ("脱敏披露策略", str(snapshot.get("redaction") or {})),
        ("导出时间 (UTC)", str(snapshot["exported_at"])),
    ]
    mih = summary.get("visual_index_stats")
    if isinstance(mih, dict) and mih.get("indexed_pages"):
        total_ms = round(float(mih.get("build_ms") or 0) + float(mih.get("query_ms") or 0), 2)
        meta_rows.append(
            (
                "MIH 视觉索引加速",
                (
                    f"{mih.get('strategy')} · 索引 {mih.get('indexed_pages')} 页 · "
                    f"剪枝 {float(mih.get('pruning_ratio') or 0) * 100:.2f}% · 耗时 {total_ms} ms"
                ),
            )
        )
    for label, val in meta_rows:
        row = meta_tbl.add_row().cells
        row[0].text = label
        row[1].text = val

    # 2. Coverage Gaps & Unpaired / Pending Folder Pairings up front (§1.2)
    doc.add_heading("一、覆盖缺口与未配对/待确认清单", level=1)
    gaps: list[dict[str, Any]] = snapshot.get("gaps") or []
    if not gaps:
        doc.add_paragraph("所选必检范围无已知缺口。")
    else:
        gtbl = doc.add_table(rows=1, cols=4)
        gtbl.style = "Table Grid"
        gh = gtbl.rows[0].cells
        gh[0].text, gh[1].text, gh[2].text, gh[3].text = "输入", "页/单元", "通道", "原因"
        for g in gaps:
            r = gtbl.add_row().cells
            r[0].text = str(g.get("input_id") or "-")
            r[1].text = str(g.get("page") if g.get("page") is not None else "-")
            r[2].text = str(g.get("channel") or "-")
            r[3].text = str(g.get("reason") or "-")

    for heading, key in (
        ("待确认配对 (pending_pairings)", "pending_pairings"),
        ("仅旧版未配对文件 (unpaired_old)", "unpaired_old"),
        ("仅新版未配对文件 (unpaired_new)", "unpaired_new"),
    ):
        items = summary.get(key) or []
        if items:
            doc.add_heading(heading, level=2)
            for item in items:
                doc.add_paragraph(str(item), style="List Bullet")

    # 2.5 Visual Clusters (if present)
    clusters = summary.get("visual_clusters") or []
    if clusters:
        doc.add_heading(f"相似图片聚簇（共 {len(clusters)} 组）", level=2)
        for cidx, cl in enumerate(clusters, start=1):
            members = [str(m.get("display_name") or m.get("input_id")) for m in (cl.get("members") or [])]
            sim_pct = float(cl.get("max_similarity") or 0) * 100
            doc.add_paragraph(
                f"聚簇 #{cidx}（{cl.get('size', len(members))} 张，最高相似 {sim_pct:.1f}%）：" + "、".join(members),
                style="List Bullet",
            )

    # 3. Pair Matrix Overview
    doc.add_heading("二、文档对核查概览", level=1)
    pairs = snapshot.get("pairs") or []
    if not pairs:
        doc.add_paragraph("无已生成文档对。")
    else:
        ptbl = doc.add_table(rows=1, cols=5)
        ptbl.style = "Table Grid"
        ph = ptbl.rows[0].cells
        ph[0].text, ph[1].text, ph[2].text, ph[3].text, ph[4].text = (
            "文档对 ID",
            "A 侧 / B 侧",
            "覆盖",
            "结论",
            "证据数",
        )
        for p in pairs:
            r = ptbl.add_row().cells
            r[0].text = str(p["pair_id"])
            a_disp = str(p.get("input_a_name") or p["input_a_id"])
            b_disp = str(p.get("input_b_name") or p["input_b_id"])
            r[1].text = f"{a_disp} vs {b_disp}"
            r[2].text = f"{p['coverage']} ({p['fully_checked_units']}/{p['selected_units']})"
            r[3].text = str(p["outcome"])
            r[4].text = str(len(p.get("evidence") or []))

    # 4. Detailed Evidence, Table Diffs & Authorized Visual Overlays/Crops
    doc.add_heading("三、成对证据明细、表格变动与视觉热区附图", level=1)
    images_map: dict[str, str] = snapshot.get("images") or {}
    for p in pairs:
        a_disp = str(p.get("input_a_name") or p["input_a_id"])
        b_disp = str(p.get("input_b_name") or p["input_b_id"])
        doc.add_heading(f"{a_disp} ↔ {b_disp} ({p['outcome']} / {p['coverage']})", level=2)

        # Embedded Table Cell & Formula Diff details if present
        tbl_rep = p.get("table_report")
        if isinstance(tbl_rep, dict) and tbl_rep.get("sheets"):
            tsum = tbl_rep.get("summary") or {}
            doc.add_paragraph(
                f"表格差异汇总：变动格 {tsum.get('changed_cells', 0)} · 仅公式变动 {tsum.get('formula_only_changes', 0)} · "
                f"新增行 {tsum.get('added_rows', 0)} · 删除行 {tsum.get('deleted_rows', 0)}"
            )
            for sh in tbl_rep["sheets"]:
                diffs = sh.get("diffs") or []
                if not diffs:
                    continue
                doc.add_paragraph(f"工作表：{sh.get('title')}（展示 {len(diffs)} 处变动）")
                dtbl = doc.add_table(rows=1, cols=4)
                dtbl.style = "Table Grid"
                dh = dtbl.rows[0].cells
                dh[0].text, dh[1].text, dh[2].text, dh[3].text = "坐标/行", "变更类型", "旧值/旧公式 (A)", "新值/新公式 (B)"
                for d in diffs[:100]:
                    dr = dtbl.add_row().cells
                    dr[0].text = str(d.get("coord") or "-")
                    dr[1].text = _KIND_LABELS.get(str(d.get("kind") or ""), str(d.get("kind") or ""))
                    old_s = str(d.get("old_val") or "")
                    if d.get("old_formula"):
                        old_s += f"\n公式: {d['old_formula']}"
                    new_s = str(d.get("new_val") or "")
                    if d.get("new_formula"):
                        new_s += f"\n公式: {d['new_formula']}"
                    dr[2].text = old_s
                    dr[3].text = new_s

        ev_list = p.get("evidence") or []
        if not ev_list:
            doc.add_paragraph("该文档对无差异或匹配证据。")
            continue

        etbl = doc.add_table(rows=1, cols=6)
        etbl.style = "Table Grid"
        eh = etbl.rows[0].cells
        eh[0].text, eh[1].text, eh[2].text, eh[3].text, eh[4].text, eh[5].text = (
            "类型",
            "通道/字段",
            "旧值 / A侧",
            "新值 / B侧",
            "审阅状态",
            "说明与批注",
        )
        for ev in ev_list:
            r = etbl.add_row().cells
            r[0].text = str(ev["type"])
            r[1].text = f"{ev['channel']}" + (f" / {ev['field']}" if ev.get("field") else "")
            r[2].text = str(ev.get("old") or "")
            r[3].text = str(ev.get("new") or "")
            r[4].text = f"{ev['review_status']} (v{ev['review_version']})"
            comments = [
                f"[{rv['operator_id']}:{rv['review_status']}] {rv['comment']}"
                for rv in (ev.get("reviews") or [])
                if rv.get("comment")
            ]
            expl = str(ev.get("explanation") or "")
            if comments:
                expl = expl + "\n" + "\n".join(comments)
            r[5].text = expl

            # Embed visual diff overlay first if computed, then side-by-side crops
            vc = ev.get("visual_compare")
            if isinstance(vc, dict) and vc.get("overlay_key"):
                ov_key = str(vc["overlay_key"])
                px_note = (
                    f"差异像素 {vc['changed_pixels']}" if vc.get("changed_pixels") is not None else ""
                )
                _embed_image_from_uri(
                    doc,
                    f"视觉差异红框热区叠加图 ({ev['evidence_id']} · A第{vc.get('page_a', 1)}页 ↔ B第{vc.get('page_b', 1)}页 {px_note})",
                    images_map.get(ov_key),
                    width_in=4.8,
                )

            for img_key in ev.get("image_keys") or []:
                _embed_image_from_uri(
                    doc,
                    f"附裁片 ({ev['evidence_id']}): {img_key}",
                    images_map.get(img_key),
                    width_in=3.2,
                )

    out = io.BytesIO()
    doc.save(out)
    return out.getvalue()
