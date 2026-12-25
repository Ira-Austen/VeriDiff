"""100% offline self-contained interactive & print-ready HTML report renderer (§6.3 & A13).

Strict invariants preserved:
- Zero external URLs (`http://` / `https://`) anywhere in output.
- Zero eager `<img` tags in static HTML DOM; images live solely inside
  `<script type="application/json" id="veridiff-report-data">` and are lazily
  mounted when a `<details>` card expands (and released immediately on collapse).
- Zero `innerHTML` usage: all untrusted text/comments render via `textContent`.
- Chromium 90+ compatible CSS & JS (no color-mix, :has, @layer, nesting, .at(), Object.hasOwn).
"""

from __future__ import annotations

import html
import json
from typing import Any


def render_offline_html_report(snapshot: dict[str, Any]) -> bytes:
    """Render enhanced Apple-grade offline HTML review report (interactive + print-to-PDF)."""
    safe_json = json.dumps(snapshot, ensure_ascii=False).replace("</", "<\\/")
    title_safe = html.escape(f"VeriDiff 离线核查报告 · {snapshot['result_id']}")
    result_id_safe = html.escape(str(snapshot["result_id"]))
    result_ver_safe = html.escape(str(snapshot["result_version"]))
    exported_safe = html.escape(str(snapshot["exported_at"]))
    cutoff_safe = html.escape(str(snapshot["review_cutoff_seq"]))

    doc = f"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8" />
<meta name="viewport" content="width=device-width, initial-scale=1" />
<title>{title_safe}</title>
<style>
  :root {{
    --bg: #f5f5f7;
    --surface: #ffffff;
    --surface-subtle: #fbfbfd;
    --well: #efeff4;
    --ink: #1d1d1f;
    --ink-2: #515154;
    --ink-3: #86868b;
    --border: #e5e5ea;
    --border-strong: #d2d2d7;
    --accent: #0071e3;
    --accent-soft: #e8f2fd;
    --del-ink: #c92a2a;
    --del-bg: #fff1f0;
    --del-mark: #ffc9c9;
    --add-ink: #18794e;
    --add-bg: #edfbf3;
    --add-mark: #b7f0cf;
    --mod-ink: #b25e09;
    --mod-bg: #fff8eb;
    --gap-ink: #9a3412;
    --gap-bg: #fff4ed;
    --formula-ink: #5b21b6;
    --formula-bg: #f3e8ff;
    --radius-lg: 14px;
    --radius-md: 10px;
    --radius-sm: 7px;
  }}
  * {{ box-sizing: border-box; }}
  body {{
    margin: 0;
    background: var(--bg);
    color: var(--ink);
    font-family: -apple-system, BlinkMacSystemFont, "SF Pro Text", "PingFang SC", "Microsoft YaHei", system-ui, sans-serif;
    font-size: 13.5px;
    line-height: 1.55;
    -webkit-font-smoothing: antialiased;
  }}
  .tabular {{ font-variant-numeric: tabular-nums; }}
  .mono {{ font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, "Cascadia Mono", monospace; }}

  /* Top Executive Header */
  .report-header {{
    background: #1d1d1f;
    color: #f5f5f7;
    padding: 22px 28px 20px;
    border-bottom: 1px solid #2c2c2e;
  }}
  .header-inner {{
    max-width: 1240px;
    margin: 0 auto;
    display: flex;
    flex-wrap: wrap;
    justify-content: space-between;
    align-items: flex-start;
    gap: 16px;
  }}
  .brand-row {{
    display: flex;
    align-items: center;
    gap: 10px;
    margin-bottom: 6px;
    flex-wrap: wrap;
  }}
  .report-header h1 {{
    margin: 0;
    font-size: 20px;
    font-weight: 600;
    letter-spacing: -0.02em;
  }}
  .meta-line {{
    font-size: 12.5px;
    color: #a1a1a6;
    display: flex;
    flex-wrap: wrap;
    gap: 14px;
  }}
  .header-actions {{
    display: flex;
    gap: 8px;
    flex-wrap: wrap;
  }}
  .btn {{
    appearance: none;
    border: 1px solid var(--border-strong);
    background: var(--surface);
    color: var(--ink);
    padding: 6px 12px;
    border-radius: 8px;
    font-size: 12.5px;
    font-weight: 500;
    cursor: pointer;
    transition: background 120ms ease, border-color 120ms ease;
  }}
  .btn:hover {{ background: #f2f2f7; }}
  .btn.primary {{
    background: var(--accent);
    border-color: var(--accent);
    color: #ffffff;
  }}
  .btn.primary:hover {{ background: #0062c4; }}
  .btn.dark {{
    background: rgba(255, 255, 255, 0.12);
    border-color: rgba(255, 255, 255, 0.22);
    color: #ffffff;
  }}
  .btn.dark:hover {{ background: rgba(255, 255, 255, 0.2); }}

  /* Main Layout */
  main {{
    max-width: 1240px;
    margin: 20px auto 56px;
    padding: 0 20px;
    display: flex;
    flex-direction: column;
    gap: 16px;
  }}

  /* Pills & Badges */
  .pill {{
    display: inline-flex;
    align-items: center;
    gap: 4px;
    padding: 2px 9px;
    border-radius: 999px;
    font-size: 11.5px;
    font-weight: 600;
    background: var(--well);
    color: var(--ink-2);
    white-space: nowrap;
  }}
  .pill.accent {{ background: var(--accent-soft); color: var(--accent); }}
  .pill.del {{ background: var(--del-bg); color: var(--del-ink); }}
  .pill.add {{ background: var(--add-bg); color: var(--add-ink); }}
  .pill.mod {{ background: var(--mod-bg); color: var(--mod-ink); }}
  .pill.gap {{ background: var(--gap-bg); color: var(--gap-ink); }}
  .pill.formula {{ background: var(--formula-bg); color: var(--formula-ink); }}
  .pill.dark-accent {{ background: rgba(10, 132, 255, 0.25); color: #8ac4ff; }}

  /* Cards & KPI Grid */
  .card {{
    background: var(--surface);
    border: 1px solid var(--border);
    border-radius: var(--radius-lg);
    padding: 18px 20px;
    box-shadow: 0 1px 2px rgba(0, 0, 0, 0.03);
  }}
  .section-title {{
    margin: 0 0 12px;
    font-size: 15px;
    font-weight: 600;
    display: flex;
    align-items: center;
    gap: 8px;
    flex-wrap: wrap;
  }}
  .kpi-grid {{
    display: grid;
    grid-template-columns: repeat(auto-fit, minmax(185px, 1fr));
    gap: 12px;
  }}
  .kpi-box {{
    background: var(--surface);
    border: 1px solid var(--border);
    border-radius: var(--radius-md);
    padding: 14px 16px;
  }}
  .kpi-label {{
    font-size: 12px;
    color: var(--ink-3);
    margin-bottom: 4px;
  }}
  .kpi-value {{
    font-size: 20px;
    font-weight: 700;
    letter-spacing: -0.02em;
    color: var(--ink);
  }}
  .kpi-sub {{
    font-size: 12px;
    color: var(--ink-2);
    margin-top: 3px;
  }}
  .bar-track {{
    height: 6px;
    background: var(--well);
    border-radius: 999px;
    overflow: hidden;
    margin-top: 8px;
  }}
  .bar-fill {{
    height: 100%;
    background: var(--accent);
    border-radius: 999px;
  }}
  .bar-fill.ok {{ background: var(--add-ink); }}
  .bar-fill.warn {{ background: #e08200; }}

  /* Interactive Filter Bar */
  .toolbar {{
    background: var(--surface);
    border: 1px solid var(--border);
    border-radius: var(--radius-md);
    padding: 10px 14px;
    display: flex;
    flex-wrap: wrap;
    align-items: center;
    justify-content: space-between;
    gap: 10px;
    box-shadow: 0 1px 3px rgba(0, 0, 0, 0.03);
  }}
  .toolbar-group {{
    display: flex;
    align-items: center;
    flex-wrap: wrap;
    gap: 8px;
  }}
  .search-input {{
    border: 1px solid var(--border-strong);
    border-radius: 8px;
    padding: 6px 10px;
    font-size: 12.5px;
    min-width: 210px;
    background: var(--surface-subtle);
    color: var(--ink);
    outline: none;
  }}
  .search-input:focus {{ border-color: var(--accent); }}
  .select-box {{
    border: 1px solid var(--border-strong);
    border-radius: 8px;
    padding: 5px 10px;
    font-size: 12.5px;
    background: var(--surface);
    color: var(--ink);
  }}

  /* Gaps List */
  .gap-list {{
    margin: 0;
    padding: 0;
    list-style: none;
    display: flex;
    flex-direction: column;
    gap: 6px;
  }}
  .gap-item {{
    padding: 8px 12px;
    border-radius: var(--radius-sm);
    background: var(--gap-bg);
    color: var(--ink);
    font-size: 12.5px;
    display: flex;
    align-items: baseline;
    gap: 8px;
    flex-wrap: wrap;
  }}

  /* Visual Clusters */
  .cluster-grid {{
    display: grid;
    grid-template-columns: repeat(auto-fill, minmax(320px, 1fr));
    gap: 12px;
    margin-top: 10px;
  }}
  .cluster-card {{
    border: 1px solid var(--border);
    border-radius: var(--radius-md);
    padding: 12px;
    background: var(--surface-subtle);
  }}
  .cluster-head {{
    display: flex;
    justify-content: space-between;
    align-items: center;
    margin-bottom: 10px;
    gap: 8px;
  }}
  .cluster-strip {{
    display: flex;
    flex-wrap: wrap;
    gap: 8px;
  }}
  .cluster-thumb {{
    width: 86px;
    display: flex;
    flex-direction: column;
    align-items: center;
    gap: 4px;
  }}
  .cluster-thumb img {{
    width: 86px;
    height: 68px;
    object-fit: cover;
    border-radius: 6px;
    border: 1px solid var(--border);
    background: var(--well);
  }}
  .cluster-thumb-name {{
    font-size: 11px;
    color: var(--ink-2);
    max-width: 86px;
    white-space: nowrap;
    overflow: hidden;
    text-overflow: ellipsis;
    text-align: center;
  }}

  /* Pair Details Accordion */
  details.pair-card {{
    background: var(--surface);
    border: 1px solid var(--border);
    border-radius: var(--radius-lg);
    overflow: hidden;
    box-shadow: 0 1px 2px rgba(0, 0, 0, 0.03);
  }}
  details.pair-card > summary {{
    cursor: pointer;
    padding: 14px 18px;
    list-style: none;
    display: flex;
    justify-content: space-between;
    align-items: center;
    gap: 12px;
    flex-wrap: wrap;
    user-select: none;
    background: var(--surface);
  }}
  details.pair-card > summary::-webkit-details-marker {{ display: none; }}
  details.pair-card[open] > summary {{
    border-bottom: 1px solid var(--border);
    background: var(--surface-subtle);
  }}
  .pair-title {{
    font-weight: 600;
    font-size: 14px;
    display: flex;
    align-items: center;
    gap: 8px;
    flex-wrap: wrap;
  }}
  .pair-meta-pills {{
    display: flex;
    align-items: center;
    gap: 6px;
    flex-wrap: wrap;
  }}
  .pair-body {{
    padding: 16px 18px 20px;
    display: flex;
    flex-direction: column;
    gap: 16px;
  }}
  .sub-block-title {{
    margin: 0 0 8px;
    font-size: 13.5px;
    font-weight: 600;
    color: var(--ink);
    display: flex;
    align-items: center;
    gap: 8px;
    flex-wrap: wrap;
  }}

  /* Visual Diff Darkroom Block */
  .vis-box {{
    border: 1px solid var(--border);
    border-radius: var(--radius-md);
    padding: 12px 14px;
    background: var(--surface-subtle);
    margin-bottom: 10px;
  }}
  .vis-bar {{
    display: flex;
    justify-content: space-between;
    align-items: center;
    flex-wrap: wrap;
    gap: 8px;
    margin-bottom: 10px;
  }}
  .vis-tabs {{
    display: inline-flex;
    background: var(--well);
    padding: 2px;
    border-radius: 8px;
    gap: 2px;
  }}
  .vis-tab {{
    border: none;
    background: transparent;
    padding: 4px 10px;
    border-radius: 6px;
    font-size: 12px;
    font-weight: 500;
    color: var(--ink-2);
    cursor: pointer;
  }}
  .vis-tab.active {{
    background: var(--surface);
    color: var(--ink);
    box-shadow: 0 1px 2px rgba(0, 0, 0, 0.08);
  }}
  .vis-side-grid {{
    display: grid;
    grid-template-columns: repeat(auto-fit, minmax(260px, 1fr));
    gap: 10px;
  }}
  .vis-frame {{
    background: var(--surface);
    border: 1px solid var(--border);
    border-radius: 8px;
    padding: 8px;
    text-align: center;
  }}
  .vis-frame-cap {{
    font-size: 11.5px;
    color: var(--ink-2);
    margin-bottom: 6px;
    font-weight: 600;
  }}
  .vis-frame img {{
    max-width: 100%;
    max-height: 460px;
    object-fit: contain;
    border-radius: 4px;
    display: block;
    margin: 0 auto;
  }}
  .curtain-stage {{
    position: relative;
    display: inline-block;
    max-width: 100%;
    border: 1px solid var(--border-strong);
    border-radius: 8px;
    overflow: hidden;
    background: #111;
  }}
  .curtain-base {{
    display: block;
    max-width: 100%;
    max-height: 480px;
    height: auto;
  }}
  .curtain-top-wrap {{
    position: absolute;
    top: 0;
    left: 0;
    bottom: 0;
    overflow: hidden;
    border-right: 2px solid var(--accent);
  }}
  .curtain-top-wrap img {{
    display: block;
    height: 100%;
    width: auto;
    max-width: none;
  }}
  .curtain-ctrl {{
    display: flex;
    align-items: center;
    gap: 10px;
    margin-top: 8px;
    font-size: 12px;
    color: var(--ink-2);
  }}
  .curtain-ctrl input[type="range"] {{
    flex: 1;
    max-width: 360px;
  }}

  /* Tables (Spreadsheet Diff & Evidence Table) */
  .table-wrap {{
    overflow-x: auto;
    border: 1px solid var(--border);
    border-radius: var(--radius-md);
  }}
  table {{
    width: 100%;
    border-collapse: collapse;
    font-size: 12.5px;
  }}
  th, td {{
    border-bottom: 1px solid var(--border);
    border-right: 1px solid var(--border);
    padding: 8px 10px;
    text-align: left;
    vertical-align: top;
    word-break: break-word;
  }}
  th:last-child, td:last-child {{ border-right: none; }}
  tr:last-child td {{ border-bottom: none; }}
  th {{
    background: #f5f5f7;
    color: var(--ink-2);
    font-weight: 600;
    font-size: 12px;
    white-space: nowrap;
  }}
  .old-cell {{ background: var(--del-bg); color: var(--ink); }}
  .new-cell {{ background: var(--add-bg); color: var(--ink); }}
  .formula-cell {{ background: var(--formula-bg); }}
  .formula-tag {{
    display: block;
    margin-top: 3px;
    font-size: 11px;
    color: var(--formula-ink);
  }}
  mark.tok-del {{
    background: var(--del-mark);
    color: var(--del-ink);
    padding: 0 2px;
    border-radius: 3px;
    text-decoration: line-through;
  }}
  mark.tok-add {{
    background: var(--add-mark);
    color: var(--add-ink);
    padding: 0 2px;
    border-radius: 3px;
    font-weight: 600;
  }}
  .comment-list {{
    margin-top: 6px;
    display: flex;
    flex-direction: column;
    gap: 4px;
  }}
  .comment-chip {{
    font-size: 11.5px;
    padding: 4px 8px;
    border-radius: 6px;
    background: var(--well);
    color: var(--ink-2);
  }}
  .lazy-img-grid {{
    display: flex;
    flex-wrap: wrap;
    gap: 8px;
    margin-top: 8px;
  }}
  .lazy-img-grid img {{
    max-width: 220px;
    max-height: 260px;
    border: 1px solid var(--border);
    border-radius: 6px;
    object-fit: contain;
    background: var(--surface);
  }}
  .empty-note {{
    color: var(--ink-3);
    font-size: 12.5px;
    margin: 4px 0;
  }}

  /* Print-to-PDF Styling */
  @media print {{
    body {{ background: #ffffff; font-size: 11.5px; }}
    .no-print, .toolbar, .header-actions, .vis-tabs, .curtain-ctrl {{ display: none !important; }}
    .report-header {{
      background: #ffffff;
      color: #111111;
      border-bottom: 2px solid #111111;
      padding: 10px 0 12px;
    }}
    .meta-line {{ color: #444444; }}
    main {{ max-width: 100%; margin: 12px 0; padding: 0; gap: 12px; }}
    .card, details.pair-card, .kpi-box, .vis-box {{
      box-shadow: none;
      break-inside: avoid;
      page-break-inside: avoid;
    }}
    details.pair-card {{ break-inside: auto; page-break-inside: auto; }}
    tr {{ break-inside: avoid; page-break-inside: avoid; }}
    .vis-frame img {{ max-height: 280px; }}
  }}
</style>
</head>
<body>
<header class="report-header">
  <div class="header-inner">
    <div>
      <div class="brand-row">
        <h1>VeriDiff 离线核查与差异审阅报告</h1>
        <span id="hdr-outcome-pill" class="pill dark-accent"></span>
        <span id="hdr-redaction-pill" class="pill dark-accent" style="display:none"></span>
      </div>
      <div class="meta-line tabular">
        <span>结果版本：{result_id_safe} (v{result_ver_safe})</span>
        <span id="hdr-mode-span"></span>
        <span>审阅截止点：#{cutoff_safe}</span>
        <span>导出时间：{exported_safe}</span>
      </div>
    </div>
    <div class="header-actions no-print">
      <button type="button" class="btn dark" id="btn-expand-all">展开全部文档对</button>
      <button type="button" class="btn dark" id="btn-collapse-all">折叠全部</button>
      <button type="button" class="btn primary" id="btn-print-pdf">打印 / 另存为 PDF</button>
    </div>
  </div>
</header>

<main>
  <section id="kpi-section" class="kpi-grid"></section>
  <section id="gaps-section" class="card"></section>
  <section id="metadata-clues-section" class="card" style="display:none"></section>
  <section id="clusters-section" class="card" style="display:none"></section>

  <div class="toolbar no-print" id="filter-toolbar">
    <div class="toolbar-group">
      <input
        type="search"
        id="filter-search"
        class="search-input"
        placeholder="搜索文件名、差异内容、单元格坐标..."
      />
      <select id="filter-channel" class="select-box" aria-label="按通道筛选">
        <option value="all">全部通道</option>
        <option value="text">正文</option>
        <option value="critical_fields">关键字段</option>
        <option value="visual">视觉</option>
        <option value="table">表格单元格</option>
        <option value="header_footer">页眉页脚</option>
      </select>
      <select id="filter-review" class="select-box" aria-label="按审阅状态筛选">
        <option value="all">全部审阅状态</option>
        <option value="PENDING">仅看未复核</option>
        <option value="CONFIRMED">仅看已确认</option>
        <option value="IGNORED">仅看已忽略</option>
      </select>
    </div>
    <div class="toolbar-group">
      <span id="filter-count" class="pill tabular"></span>
    </div>
  </div>

  <section id="pairs-section" style="display:flex;flex-direction:column;gap:14px"></section>
</main>

<script type="application/json" id="veridiff-report-data">{safe_json}</script>
<script>
(function() {{
  "use strict";

  var data = JSON.parse(document.getElementById("veridiff-report-data").textContent);

  var OUTCOME_MAP = {{
    CHANGES_FOUND: {{ label: "发现差异", cls: "mod" }},
    NO_CHANGE_FOUND: {{ label: "无变化", cls: "add" }},
    MATCHES_FOUND: {{ label: "存在重复", cls: "del" }},
    NO_MATCH_FOUND: {{ label: "未见重复", cls: "add" }},
    INCONCLUSIVE: {{ label: "待人工复核", cls: "gap" }}
  }};

  var MODE_MAP = {{
    pair_diff: "1v1 精细差异比对",
    all_to_all: "NvN 全量查重矩阵",
    one_to_many: "1vN 基准查重",
    folder_pair_diff: "文件夹结构对比",
    corpus_search: "参考语料库检索"
  }};

  var CHANNEL_MAP = {{
    text: "正文",
    critical_fields: "关键字段",
    visual: "视觉",
    table: "表格单元格",
    header_footer: "页眉页脚",
    metadata: "元数据",
    semantic: "语义"
  }};

  var TYPE_MAP = {{
    DIFF_ADD: {{ label: "新增", cls: "add" }},
    DIFF_DEL: {{ label: "删除", cls: "del" }},
    DIFF_MOD: {{ label: "修改", cls: "mod" }},
    DIFF_MOVE: {{ label: "移动", cls: "mod" }},
    FIELD_DIFF: {{ label: "字段差异", cls: "del" }},
    VISUAL_DIFF: {{ label: "视觉差异", cls: "gap" }},
    MATCH_EXACT: {{ label: "完全一致", cls: "accent" }},
    MATCH_FUZZY: {{ label: "高度相似", cls: "mod" }},
    NEEDS_REVIEW: {{ label: "视觉候选待核", cls: "gap" }}
  }};

  var REVIEW_MAP = {{
    CONFIRMED: {{ label: "已确认", cls: "add" }},
    IGNORED: {{ label: "已忽略", cls: "" }},
    PENDING: {{ label: "待复核", cls: "mod" }}
  }};

  var GAP_DESC = {{
    MINERU_NO_BODY_WITH_VISIBLE_CONTENT: "页面有可见内容但未提取到正文，请对照原页。",
    MINERU_UNREADABLE_TABLE: "表格未提取到文字，请核对表内数据。",
    MINERU_TABLE_GRID_REVIEW: "表格行列或续接关系待核，请对照原页检查数值和合并单元格。",
    MINERU_IMAGE_OCR_REVIEW: "图片或图表区域已补做 OCR，请对照原图核实。",
    MINERU_UNREADABLE_REGION: "图片、图表或公式区域未提取到文字，请查看原页。",
    MINERU_SEAL_OVERLAP_REVIEW: "印章框与正文区域重叠，请核对被遮挡的文字和数字。",
    UNPAIRED_VISUAL_PAGE: "该页在另一侧未找到对应页（疑似新增或删除页），请核对原页。",
    VISUAL_CANDIDATE_UNVERIFIED: "感知指纹相近但像素非完全一致，需人工确认。",
    VISUAL_ALIGNMENT_UNCERTAIN: "双侧尺寸或版面差异过大，无法自动仿射配准，请并排核对。",
    FORMULA_CACHE_MISSING: "电子表格存在公式单元格缺少缓存计算值（标为 UNKNOWN），请核对公式。",
    MISSING_VISUAL_BASELINE_CROSS_FORMAT: "跨格式文档缺少同源视觉基线，已仅就文本/表格通道完成比对。"
  }};

  function el(tag, className, text) {{
    var node = document.createElement(tag);
    if (className) node.className = className;
    if (text !== undefined && text !== null) node.textContent = String(text);
    return node;
  }}

  function pill(text, cls) {{
    return el("span", "pill" + (cls ? " " + cls : ""), text);
  }}

  function outcomeInfo(code) {{
    return OUTCOME_MAP[code] || {{ label: String(code || "未知"), cls: "" }};
  }}

  function typeInfo(code) {{
    return TYPE_MAP[code] || {{ label: String(code || "事件"), cls: "" }};
  }}

  function reviewInfo(code) {{
    return REVIEW_MAP[code] || {{ label: String(code || "待复核"), cls: "mod" }};
  }}

  // Safe char-level diff highlighting using pure textContent nodes (Chromium 90+ compatible)
  function appendInlineDiff(container, oldStr, newStr, side) {{
    var a = oldStr ? String(oldStr) : "";
    var b = newStr ? String(newStr) : "";
    var text = side === "old" ? a : b;
    if (!text) {{
      container.appendChild(el("span", "empty-note", "(无)"));
      return;
    }}
    if (!a || !b || a === b || a.length > 600 || b.length > 600) {{
      if (!a && side === "new") {{
        container.appendChild(el("mark", "tok-add", b));
      }} else if (!b && side === "old") {{
        container.appendChild(el("mark", "tok-del", a));
      }} else {{
        container.textContent = text;
      }}
      return;
    }}
    // Fast common prefix + common suffix split (zero O(N*M) stall on long paragraphs)
    var p = 0;
    var minLen = Math.min(a.length, b.length);
    while (p < minLen && a.charCodeAt(p) === b.charCodeAt(p)) p += 1;
    var sa = a.length;
    var sb = b.length;
    while (sa > p && sb > p && a.charCodeAt(sa - 1) === b.charCodeAt(sb - 1)) {{
      sa -= 1;
      sb -= 1;
    }}
    var prefix = text.slice(0, p);
    var mid = side === "old" ? a.slice(p, sa) : b.slice(p, sb);
    var suffix = side === "old" ? a.slice(sa) : b.slice(sb);
    if (prefix) container.appendChild(document.createTextNode(prefix));
    if (mid) container.appendChild(el("mark", side === "old" ? "tok-del" : "tok-add", mid));
    if (suffix) container.appendChild(document.createTextNode(suffix));
  }}

  // 1. Header pills
  var hdrOut = document.getElementById("hdr-outcome-pill");
  hdrOut.textContent = outcomeInfo(data.outcome).label + " · " + (data.coverage === "COMPLETE" ? "完整覆盖" : "部分覆盖");
  document.getElementById("hdr-mode-span").textContent =
    "模式：" + (MODE_MAP[data.compare_mode] || data.compare_mode) + " (" + data.profile_id + ")";

  var red = data.redaction || {{}};
  var redTags = [];
  if (red.reveal_text === false) redTags.push("已脱敏正文");
  if (red.reveal_images === false) redTags.push("已脱敏图像");
  if (red.reveal_comments === false) redTags.push("已脱敏批注");
  if (red.reveal_metadata === false) redTags.push("已脱敏路径元数据");
  if (redTags.length > 0) {{
    var rp = document.getElementById("hdr-redaction-pill");
    rp.style.display = "inline-flex";
    rp.textContent = redTags.join(" · ");
  }}

  // 2. KPI Grid
  var kpiRoot = document.getElementById("kpi-section");
  var covPct = data.selected_units > 0 ? Math.round((data.fully_checked_units / data.selected_units) * 100) : 0;
  var rstats = data.review_stats || {{ total_evidence: 0, confirmed: 0, ignored: 0, pending: 0 }};

  function addKpi(label, value, sub, pct, barCls) {{
    var box = el("div", "kpi-box");
    box.appendChild(el("div", "kpi-label", label));
    box.appendChild(el("div", "kpi-value tabular", value));
    if (sub) box.appendChild(el("div", "kpi-sub tabular", sub));
    if (typeof pct === "number") {{
      var track = el("div", "bar-track");
      var fill = el("div", "bar-fill" + (barCls ? " " + barCls : ""));
      fill.style.width = Math.max(0, Math.min(100, pct)) + "%";
      track.appendChild(fill);
      box.appendChild(track);
    }}
    kpiRoot.appendChild(box);
  }}

  addKpi(
    "必检单元覆盖完整度",
    covPct + "%",
    data.fully_checked_units + " / " + data.selected_units + " 单元（" + (data.coverage === "COMPLETE" ? "完整" : "含未核项") + "）",
    covPct,
    data.coverage === "COMPLETE" ? "ok" : "warn"
  );
  addKpi(
    "比对关系与发现证据",
    (data.pairs || []).length + " 组",
    "共 " + rstats.total_evidence + " 条核查证据",
    null
  );
  var revDone = (rstats.confirmed || 0) + (rstats.ignored || 0);
  var revPct = rstats.total_evidence > 0 ? Math.round((revDone / rstats.total_evidence) * 100) : 100;
  addKpi(
    "人工复核进度",
    revDone + " / " + rstats.total_evidence,
    "已确认 " + (rstats.confirmed || 0) + " · 已忽略 " + (rstats.ignored || 0) + " · 待核 " + (rstats.pending || 0),
    revPct,
    revPct === 100 ? "ok" : ""
  );

  var mih = (data.summary && data.summary.visual_index_stats) || null;
  if (mih && mih.indexed_pages > 0) {{
    var totalMs = ((mih.build_ms || 0) + (mih.query_ms || 0)).toFixed(1);
    addKpi(
      "MIH 大图库无损索引",
      (mih.pruning_ratio * 100).toFixed(2) + "% 剪枝",
      mih.indexed_pages + " 页 · " + mih.strategy + " · " + totalMs + " ms",
      Math.round(mih.pruning_ratio * 100),
      "ok"
    );
  }}

  function groupGaps(gapsList) {{
    var grouped = [];
    var byKey = {{}};
    for (var i = 0; i < (gapsList || []).length; i += 1) {{
      var g = gapsList[i];
      var key = String(g.channel || "") + "|" + String(g.reason || "") + "|" + String(g.page || "");
      if (byKey[key]) {{
        byKey[key].count += 1;
      }} else {{
        var entry = {{ channel: g.channel, reason: g.reason, page: g.page, count: 1 }};
        byKey[key] = entry;
        grouped.push(entry);
      }}
    }}
    return grouped;
  }}

  // 3. Coverage Gaps & Folder Unpaired
  var gapsEl = document.getElementById("gaps-section");
  var topGroupedGaps = groupGaps(data.gaps || []);
  var gTitle = el("h2", "section-title");
  gTitle.appendChild(el("span", "", "一、覆盖缺口与待核事项"));
  gTitle.appendChild(pill((data.gaps || []).length + " 项", (data.gaps || []).length > 0 ? "gap" : "add"));
  gapsEl.appendChild(gTitle);

  if (topGroupedGaps.length === 0) {{
    gapsEl.appendChild(el("p", "empty-note", "所选必检范围无已知缺口，核查覆盖完整。"));
  }} else {{
    var gul = el("ul", "gap-list");
    for (var gi = 0; gi < topGroupedGaps.length; gi += 1) {{
      var g = topGroupedGaps[gi];
      var li = el("li", "gap-item");
      li.appendChild(pill(CHANNEL_MAP[g.channel] || g.channel || "通用", "gap"));
      if (g.page) li.appendChild(pill("第 " + g.page + " 页", ""));
      if (g.count > 1) li.appendChild(pill("×" + g.count + " 处", "mod"));
      var reasonKey = String(g.reason || "").split(":")[0];
      var desc = GAP_DESC[reasonKey] || g.reason || "存在未核项";
      li.appendChild(el("span", "", desc + (g.reason && GAP_DESC[reasonKey] && g.reason !== reasonKey ? " (" + g.reason + ")" : "")));
      gul.appendChild(li);
    }}
    gapsEl.appendChild(gul);
  }}

  var sumObj = data.summary || {{}};
  var folderSections = [
    ["待确认配对", sumObj.pending_pairings],
    ["仅旧版未配对文件", sumObj.unpaired_old],
    ["仅新版未配对文件", sumObj.unpaired_new]
  ];
  for (var fi = 0; fi < folderSections.length; fi += 1) {{
    var fList = folderSections[fi][1];
    if (fList && fList.length > 0) {{
      var fHead = el("div", "", folderSections[fi][0] + "（" + fList.length + " 项）");
      fHead.style.fontWeight = "600";
      fHead.style.marginTop = "10px";
      gapsEl.appendChild(fHead);
      var ful = el("ul", "gap-list");
      for (var fj = 0; fj < fList.length; fj += 1) {{
        var item = fList[fj];
        var label = item.display_name || item.original_relpath || item.old_relpath || JSON.stringify(item);
        ful.appendChild(el("li", "gap-item", label));
      }}
      gapsEl.appendChild(ful);
    }}
  }}

  // 3.5 Document Provenance / Metadata Clues
  var metaClues = (sumObj.metadata_clues) || [];
  if (metaClues.length > 0) {{
    var mSec = document.getElementById("metadata-clues-section");
    mSec.style.display = "block";
    var mTitle = el("h2", "section-title");
    mTitle.appendChild(el("span", "", "文档属性与同源线索"));
    mTitle.appendChild(pill(metaClues.length + " 项", "mod"));
    mSec.appendChild(mTitle);
    var mWrap = el("div", "table-wrap");
    var mTbl = el("table");
    var mHead = el("thead");
    var mHr = el("tr");
    var mCols = ["显著度", "线索类型", "一致属性值", "涉及文档", "说明"];
    for (var mci = 0; mci < mCols.length; mci += 1) mHr.appendChild(el("th", "", mCols[mci]));
    mHead.appendChild(mHr);
    mTbl.appendChild(mHead);
    var mBody = el("tbody");
    var inpLabels = {{}};
    for (var ipi = 0; ipi < (data.pairs || []).length; ipi += 1) {{
      var pp = data.pairs[ipi];
      if (pp.input_a_id && pp.side_a_label) inpLabels[pp.input_a_id] = pp.side_a_label;
      if (pp.input_b_id && pp.side_b_label) inpLabels[pp.input_b_id] = pp.side_b_label;
    }}
    for (var mi = 0; mi < metaClues.length; mi += 1) {{
      var clue = metaClues[mi];
      var mtr = el("tr");
      var confCls = clue.confidence === "high" ? "del" : (clue.confidence === "medium" ? "mod" : "");
      var confTxt = clue.confidence === "high" ? "高显著" : (clue.confidence === "medium" ? "中参考" : "提示");
      var ctd = el("td");
      ctd.appendChild(pill(confTxt, confCls));
      mtr.appendChild(ctd);
      mtr.appendChild(el("td", "", clue.label || clue.clue_type || ""));
      mtr.appendChild(el("td", "mono", clue.value || ""));
      var dtd = el("td");
      var dIds = clue.doc_ids || [];
      for (var di = 0; di < dIds.length; di += 1) {{
        dtd.appendChild(pill(inpLabels[dIds[di]] || dIds[di], ""));
      }}
      mtr.appendChild(dtd);
      mtr.appendChild(el("td", "", clue.explanation || ""));
      mBody.appendChild(mtr);
    }}
    mTbl.appendChild(mBody);
    mWrap.appendChild(mTbl);
    mSec.appendChild(mWrap);
  }}

  // 4. Visual Clusters (Lazy-mounted on expand)
  var clusters = (sumObj.visual_clusters) || [];
  if (clusters.length > 0) {{
    var cSec = document.getElementById("clusters-section");
    cSec.style.display = "block";
    var cDet = el("details");
    var cSum = el("summary");
    cSum.style.cursor = "pointer";
    cSum.style.fontWeight = "600";
    cSum.style.fontSize = "15px";
    cSum.textContent = "二、相似图片聚簇（共 " + clusters.length + " 组，点击展开缩略图）";
    cDet.appendChild(cSum);
    var cBody = el("div");
    cDet.appendChild(cBody);
    cDet.addEventListener("toggle", function() {{
      if (!cDet.open) {{
        cBody.textContent = "";
        return;
      }}
      cBody.textContent = "";
      var grid = el("div", "cluster-grid");
      for (var ci = 0; ci < clusters.length; ci += 1) {{
        var cl = clusters[ci];
        var card = el("div", "cluster-card");
        var head = el("div", "cluster-head");
        head.appendChild(el("strong", "", "聚簇 #" + (ci + 1) + " · " + cl.size + " 张"));
        head.appendChild(pill("最高相似 " + ((cl.max_similarity || 0) * 100).toFixed(1) + "%", "accent"));
        card.appendChild(head);
        var strip = el("div", "cluster-strip");
        var members = cl.members || [];
        for (var mi = 0; mi < members.length; mi += 1) {{
          var mem = members[mi];
          var slot = el("div", "cluster-thumb");
          var tKey = mem.thumbnail_key;
          if (tKey && data.images && data.images[tKey]) {{
            var tImg = document.createElement("img");
            tImg.loading = "lazy";
            tImg.alt = mem.display_name || mem.input_id;
            tImg.src = data.images[tKey];
            slot.appendChild(tImg);
          }}
          slot.appendChild(el("div", "cluster-thumb-name", mem.display_name || mem.input_id));
          strip.appendChild(slot);
        }}
        card.appendChild(strip);
        grid.appendChild(card);
      }}
      cBody.appendChild(grid);
    }});
    cSec.appendChild(cDet);
  }}

  // Helper: build visual diff inspector (Overlay / Side-by-Side / Curtain)
  function buildVisualInspector(vc, ev) {{
    var box = el("div", "vis-box");
    var bar = el("div", "vis-bar");

    var leftInfo = el("div", "pair-meta-pills");
    var pageText = "视觉页对照";
    if (vc.page_a || vc.page_b) {{
      pageText = "A 第 " + (vc.page_a || 1) + " 页 ↔ B 第 " + (vc.page_b || 1) + " 页";
    }}
    leftInfo.appendChild(el("strong", "", pageText));
    if (typeof vc.changed_pixels === "number") {{
      leftInfo.appendChild(pill("差异像素 " + vc.changed_pixels, vc.changed_pixels > 0 ? "gap" : "add"));
    }}
    if (typeof vc.changed_ratio === "number" && vc.changed_ratio > 0) {{
      leftInfo.appendChild(pill("差异占比 " + (vc.changed_ratio * 100).toFixed(2) + "%", "mod"));
    }}
    if (typeof vc.pdq_distance === "number") {{
      leftInfo.appendChild(pill("PDQ 汉明距 " + vc.pdq_distance, ""));
    }}
    if (typeof vc.visual_similarity === "number") {{
      leftInfo.appendChild(pill("感知相似 " + (vc.visual_similarity * 100).toFixed(1) + "%", "accent"));
    }}
    bar.appendChild(leftInfo);

    var hasA = Boolean(vc.key_a && data.images && data.images[vc.key_a]);
    var hasB = Boolean(vc.key_b && data.images && data.images[vc.key_b]);
    var hasOv = Boolean(vc.overlay_key && data.images && data.images[vc.overlay_key]);

    var defaultMode = hasOv ? "overlay" : "side";
    var tabs = el("div", "vis-tabs no-print");
    var stage = el("div");

    function renderMode(mode) {{
      stage.textContent = "";
      var btns = tabs.querySelectorAll("button");
      for (var bi = 0; bi < btns.length; bi += 1) {{
        if (btns[bi].getAttribute("data-mode") === mode) btns[bi].className = "vis-tab active";
        else btns[bi].className = "vis-tab";
      }}

      if (mode === "overlay" && hasOv) {{
        var ovGrid = el("div", "vis-side-grid");
        var ovFrame = el("div", "vis-frame");
        ovFrame.appendChild(el("div", "vis-frame-cap", "红框差异热区叠加图（红色为像素变动区域）"));
        var ovImg = document.createElement("img");
        ovImg.loading = "lazy";
        ovImg.alt = "视觉差异叠加图";
        ovImg.src = data.images[vc.overlay_key];
        ovFrame.appendChild(ovImg);
        ovGrid.appendChild(ovFrame);

        if (hasA && hasB) {{
          var refFrame = el("div", "vis-frame");
          refFrame.appendChild(el("div", "vis-frame-cap", "B 侧（目标页）原图对照"));
          var bImg = document.createElement("img");
          bImg.loading = "lazy";
          bImg.alt = "B 侧原图";
          bImg.src = data.images[vc.key_b];
          refFrame.appendChild(bImg);
          ovGrid.appendChild(refFrame);
        }}
        stage.appendChild(ovGrid);
        return;
      }}

      if (mode === "curtain" && hasA && hasB) {{
        var wrap = el("div");
        wrap.style.textAlign = "center";
        var cs = el("div", "curtain-stage");
        var baseImg = document.createElement("img");
        baseImg.className = "curtain-base";
        baseImg.alt = "B 侧底图";
        baseImg.src = data.images[vc.aligned_b_key || vc.key_b];
        cs.appendChild(baseImg);

        var topWrap = el("div", "curtain-top-wrap");
        topWrap.style.width = "50%";
        var topImg = document.createElement("img");
        topImg.alt = "A 侧卷帘图";
        topImg.src = data.images[vc.key_a];
        topWrap.appendChild(topImg);
        cs.appendChild(topWrap);
        wrap.appendChild(cs);

        var ctrl = el("div", "curtain-ctrl no-print");
        ctrl.appendChild(el("span", "", "← A 侧原图"));
        var slider = document.createElement("input");
        slider.type = "range";
        slider.id = "curtain-range-" + String(ev.evidence_id || "vis");
        slider.name = "curtain_range_" + String(ev.evidence_id || "vis");
        slider.min = "0";
        slider.max = "100";
        slider.value = "50";
        slider.setAttribute("aria-label", "卷帘位置滑块");
        var pctLabel = el("span", "tabular", "50%");
        slider.addEventListener("input", function() {{
          topWrap.style.width = slider.value + "%";
          pctLabel.textContent = slider.value + "%";
        }});
        ctrl.appendChild(slider);
        ctrl.appendChild(el("span", "", "B 侧原图 →"));
        ctrl.appendChild(pctLabel);
        wrap.appendChild(ctrl);
        stage.appendChild(wrap);
        return;
      }}

      // Default: Side by side
      var sGrid = el("div", "vis-side-grid");
      if (hasA) {{
        var fa = el("div", "vis-frame");
        fa.appendChild(el("div", "vis-frame-cap", "A 侧（基准原图）"));
        var ia = document.createElement("img");
        ia.loading = "lazy";
        ia.alt = "A 侧原图";
        ia.src = data.images[vc.key_a];
        fa.appendChild(ia);
        sGrid.appendChild(fa);
      }}
      if (hasB) {{
        var fb = el("div", "vis-frame");
        fb.appendChild(el("div", "vis-frame-cap", "B 侧（目标原图）"));
        var ib = document.createElement("img");
        ib.loading = "lazy";
        ib.alt = "B 侧原图";
        ib.src = data.images[vc.key_b];
        fb.appendChild(ib);
        sGrid.appendChild(fb);
      }}
      stage.appendChild(sGrid);
    }}

    var modeDefs = [];
    if (hasOv) modeDefs.push(["overlay", "差异热区图"]);
    if (hasA || hasB) modeDefs.push(["side", "左右并排"]);
    if (hasA && hasB) modeDefs.push(["curtain", "卷帘对比"]);

    for (var mi = 0; mi < modeDefs.length; mi += 1) {{
      (function(mKey, mLabel) {{
        var b = el("button", "vis-tab", mLabel);
        b.type = "button";
        b.setAttribute("data-mode", mKey);
        b.addEventListener("click", function() {{ renderMode(mKey); }});
        tabs.appendChild(b);
      }})(modeDefs[mi][0], modeDefs[mi][1]);
    }}
    bar.appendChild(tabs);
    box.appendChild(bar);
    if (ev.explanation) {{
      var note = el("div", "empty-note", ev.explanation);
      note.style.marginBottom = "8px";
      box.appendChild(note);
    }}
    box.appendChild(stage);
    renderMode(defaultMode);
    return box;
  }}

  // Helper: build Table Cell & Formula Diff section
  function buildTableReportSection(tableReport) {{
    var wrap = el("div");
    var title = el("h3", "sub-block-title");
    title.appendChild(el("span", "", "表格单元格与公式双通道差异明细"));
    var s = tableReport.summary || {{}};
    if (s.changed_cells) title.appendChild(pill("变动格 " + s.changed_cells, "mod"));
    if (s.formula_only_changes) title.appendChild(pill("仅公式变动 " + s.formula_only_changes, "formula"));
    if (s.added_rows) title.appendChild(pill("新增行 " + s.added_rows, "add"));
    if (s.deleted_rows) title.appendChild(pill("删除行 " + s.deleted_rows, "del"));
    wrap.appendChild(title);

    var sheets = tableReport.sheets || [];
    for (var si = 0; si < sheets.length; si += 1) {{
      var sh = sheets[si];
      var shHead = el("div", "pair-meta-pills");
      shHead.style.margin = "8px 0 6px";
      shHead.appendChild(el("strong", "", "工作表：" + sh.title));
      if (sh.status === "only_a") shHead.appendChild(pill("仅 A 侧存在", "del"));
      else if (sh.status === "only_b") shHead.appendChild(pill("仅 B 侧存在", "add"));
      else if (sh.status === "equal") shHead.appendChild(pill("无变动", "add"));
      else shHead.appendChild(pill("含差异", "mod"));
      if (sh.key_col_label) shHead.appendChild(pill("主键列：" + sh.key_col_label, "accent"));
      wrap.appendChild(shHead);

      var diffs = sh.diffs || [];
      if (diffs.length === 0) {{
        wrap.appendChild(el("p", "empty-note", sh.status === "equal" ? "该工作表所有单元格与公式均一致。" : "详见文档结构状态。"));
        continue;
      }}

      var tw = el("div", "table-wrap");
      var tbl = el("table");
      var thead = el("thead");
      var hr = el("tr");
      var cols = ["坐标 / 行", "变更类型", "旧值 / 旧公式（A 侧）", "新值 / 新公式（B 侧）"];
      for (var ci = 0; ci < cols.length; ci += 1) hr.appendChild(el("th", "", cols[ci]));
      thead.appendChild(hr);
      tbl.appendChild(thead);

      var tbody = el("tbody");
      for (var di = 0; di < diffs.length; di += 1) {{
        var d = diffs[di];
        var tr = el("tr");
        tr.appendChild(el("td", "mono tabular", d.coord || "-"));

        var kindTd = el("td");
        if (d.kind === "formula_changed") kindTd.appendChild(pill("仅公式变动", "formula"));
        else if (d.kind === "add" || d.kind === "row_add") kindTd.appendChild(pill(d.kind === "row_add" ? "新增整行" : "新增单元格", "add"));
        else if (d.kind === "del" || d.kind === "row_del") kindTd.appendChild(pill(d.kind === "row_del" ? "删除整行" : "删除单元格", "del"));
        else if ((d.old_formula || null) !== (d.new_formula || null)) kindTd.appendChild(pill("数值与公式变动", "formula"));
        else kindTd.appendChild(pill("数值修改", "mod"));
        tr.appendChild(kindTd);

        var oldTd = el("td", d.kind === "formula_changed" ? "formula-cell mono" : "old-cell mono");
        oldTd.appendChild(document.createTextNode(d.old_val !== null && d.old_val !== undefined ? String(d.old_val) : ""));
        if (d.old_formula) oldTd.appendChild(el("span", "formula-tag", "公式: " + d.old_formula));
        tr.appendChild(oldTd);

        var newTd = el("td", d.kind === "formula_changed" ? "formula-cell mono" : "new-cell mono");
        newTd.appendChild(document.createTextNode(d.new_val !== null && d.new_val !== undefined ? String(d.new_val) : ""));
        if (d.new_formula) newTd.appendChild(el("span", "formula-tag", "公式: " + d.new_formula));
        tr.appendChild(newTd);

        tbody.appendChild(tr);
      }}
      tbl.appendChild(tbody);
      tw.appendChild(tbl);
      wrap.appendChild(tw);

      if (sh.truncated_count > 0) {{
        wrap.appendChild(el("p", "empty-note", "（其余 " + sh.truncated_count + " 处表格差异已折叠，可在 VeriDiff 客户端或 JSON/CSV 快照中查看完整明细）"));
      }}
    }}
    return wrap;
  }}

  // 5. Render Pair Cards with Filtering & Strict Lazy Mount/Unmount
  var pairsRoot = document.getElementById("pairs-section");
  var searchEl = document.getElementById("filter-search");
  var chanEl = document.getElementById("filter-channel");
  var revEl = document.getElementById("filter-review");
  var countEl = document.getElementById("filter-count");

  var pairNodes = [];

  function mountPairBody(pair, body, chFilter, revFilter, q) {{
    body.textContent = "";

    // Pair summary strip
    var m = pair.metrics || {{}};
    var metaStrip = el("div", "pair-meta-pills");
    metaStrip.appendChild(pill("覆盖：" + pair.fully_checked_units + "/" + pair.selected_units, pair.coverage === "COMPLETE" ? "add" : "gap"));
    if (m.after_deduction && typeof m.after_deduction.coverage_a === "number") {{
      var simMax = Math.max(m.after_deduction.coverage_a, m.after_deduction.coverage_b || 0);
      var beforeMax = (m.before_deduction && typeof m.before_deduction.coverage_a === "number")
        ? Math.max(m.before_deduction.coverage_a, m.before_deduction.coverage_b || 0)
        : simMax;
      var exclChars = (m.template_excluded_chars_a || 0) + (m.template_excluded_chars_b || 0);
      if (exclChars > 0 || Math.abs(beforeMax - simMax) >= 0.001) {{
        metaStrip.appendChild(
          pill(
            "扣除前 " + (beforeMax * 100).toFixed(1) + "% → 净重复 " + (simMax * 100).toFixed(1) + "%" +
            (exclChars > 0 ? "（已扣基准 " + exclChars + " 字）" : ""),
            "accent"
          )
        );
      }} else {{
        metaStrip.appendChild(pill("文本净重复率 " + (simMax * 100).toFixed(1) + "%", "accent"));
      }}
    }}
    if (m.visual_summary && typeof m.visual_summary.max_similarity === "number") {{
      metaStrip.appendChild(pill("视觉最高相似 " + (m.visual_summary.max_similarity * 100).toFixed(1) + "%", "accent"));
    }}
    body.appendChild(metaStrip);

    // Pair-level gaps (deduplicated)
    var pairGroupedGaps = groupGaps(pair.gaps || []);
    if (pairGroupedGaps.length > 0) {{
      var pGap = el("ul", "gap-list");
      for (var pgi = 0; pgi < pairGroupedGaps.length; pgi += 1) {{
        var g = pairGroupedGaps[pgi];
        var rKey = String(g.reason || "").split(":")[0];
        var pli = el("li", "gap-item");
        pli.appendChild(pill(CHANNEL_MAP[g.channel] || g.channel || "通用", "gap"));
        if (g.count > 1) pli.appendChild(pill("×" + g.count + " 处", "mod"));
        pli.appendChild(el("span", "", GAP_DESC[rKey] || g.reason || ""));
        pGap.appendChild(pli);
      }}
      body.appendChild(pGap);
    }}

    // Visual Diff Inspectors (if images revealed & visual_compare present)
    var visEvs = (pair.evidence || []).filter(function(e) {{
      return e.visual_compare && (chFilter === "all" || chFilter === "visual");
    }});
    if (visEvs.length > 0) {{
      var visWrap = el("div");
      visWrap.appendChild(el("h3", "sub-block-title", "视觉差异核验与热区对比（" + visEvs.length + " 处）"));
      for (var vi = 0; vi < visEvs.length; vi += 1) {{
        visWrap.appendChild(buildVisualInspector(visEvs[vi].visual_compare, visEvs[vi]));
      }}
      body.appendChild(visWrap);
    }}

    // Table Cell & Formula Diff section
    if (pair.table_report && pair.table_report.sheets && pair.table_report.sheets.length > 0 && (chFilter === "all" || chFilter === "table")) {{
      body.appendChild(buildTableReportSection(pair.table_report));
    }}

    // Filtered Evidence Table
    var filteredEv = (pair.evidence || []).filter(function(ev) {{
      if (chFilter !== "all" && ev.channel !== chFilter) return false;
      if (revFilter !== "all" && ev.review_status !== revFilter) return false;
      if (q) {{
        var hay = [ev.type, ev.channel, ev.field, ev.old, ev.new, ev.explanation].join(" ").toLowerCase();
        if (hay.indexOf(q) === -1) return false;
      }}
      return true;
    }});

    var evHeading = el("h3", "sub-block-title");
    evHeading.appendChild(el("span", "", "核查证据明细"));
    evHeading.appendChild(pill(filteredEv.length + " / " + (pair.evidence || []).length + " 条", ""));
    body.appendChild(evHeading);

    if (filteredEv.length === 0) {{
      body.appendChild(el("p", "empty-note", "当前筛选条件下无匹配证据条目。"));
      return;
    }}

    var tw = el("div", "table-wrap");
    var tbl = el("table");
    var thead = el("thead");
    var hr = el("tr");
    var headers = ["类型 / 通道", "位置 / 字段", "旧值 / A 侧", "新值 / B 侧", "审阅状态", "说明与复核记录"];
    for (var hi = 0; hi < headers.length; hi += 1) hr.appendChild(el("th", "", headers[hi]));
    thead.appendChild(hr);
    tbl.appendChild(thead);

    var tbody = el("tbody");
    for (var ei = 0; ei < filteredEv.length; ei += 1) {{
      var ev = filteredEv[ei];
      var tr = el("tr");

      // Col 0: Type & Channel
      var tdType = el("td");
      var ti = typeInfo(ev.type);
      tdType.appendChild(pill(ti.label, ti.cls));
      tdType.appendChild(document.createTextNode(" "));
      tdType.appendChild(pill(CHANNEL_MAP[ev.channel] || ev.channel, ""));
      tr.appendChild(tdType);

      // Col 1: Field / Page Anchor
      var tdField = el("td", "mono");
      var locParts = [];
      if (ev.field) locParts.push(ev.field);
      if (ev.anchors && ev.anchors.length > 0) {{
        var pages = [];
        for (var ai = 0; ai < ev.anchors.length; ai += 1) {{
          var anc = ev.anchors[ai];
          if (anc.unit_index) pages.push(anc.side + "P" + anc.unit_index);
        }}
        if (pages.length > 0) locParts.push(pages.slice(0, 2).join(" / "));
      }}
      tdField.textContent = locParts.join(" · ") || "-";
      tr.appendChild(tdField);

      // Col 2: Old with char-level highlight
      var tdOld = el("td", "old-cell mono");
      appendInlineDiff(tdOld, ev.old, ev.new, "old");
      tr.appendChild(tdOld);

      // Col 3: New with char-level highlight
      var tdNew = el("td", "new-cell mono");
      appendInlineDiff(tdNew, ev.old, ev.new, "new");
      tr.appendChild(tdNew);

      // Col 4: Review Status
      var tdRev = el("td");
      var ri = reviewInfo(ev.review_status);
      tdRev.appendChild(pill(ri.label + " v" + (ev.review_version || 1), ri.cls));
      tr.appendChild(tdRev);

      // Col 5: Explanation + Comments + Lazy Image Crops
      var tdExpl = el("td");
      tdExpl.appendChild(el("div", "", ev.explanation || ""));
      if (ev.reviews && ev.reviews.length > 0) {{
        var cl = el("div", "comment-list");
        for (var rvi = 0; rvi < ev.reviews.length; rvi += 1) {{
          var rv = ev.reviews[rvi];
          if (rv.comment || rv.review_status) {{
            cl.appendChild(
              el(
                "div",
                "comment-chip",
                "[" + rv.operator_id + " · " + reviewInfo(rv.review_status).label + "] " + (rv.comment || "（无附言）")
              )
            );
          }}
        }}
        tdExpl.appendChild(cl);
      }}
      if (ev.image_keys && ev.image_keys.length > 0 && !ev.visual_compare) {{
        var grid = el("div", "lazy-img-grid");
        for (var ki = 0; ki < ev.image_keys.length; ki += 1) {{
          var key = ev.image_keys[ki];
          if (data.images && data.images[key]) {{
            var img = document.createElement("img");
            img.loading = "lazy";
            img.alt = key;
            img.src = data.images[key];
            grid.appendChild(img);
          }}
        }}
        tdExpl.appendChild(grid);
      }}
      tr.appendChild(tdExpl);
      tbody.appendChild(tr);
    }}
    tbl.appendChild(tbody);
    tw.appendChild(tbl);
    body.appendChild(tw);
  }}

  function renderPairsList() {{
    var q = (searchEl.value || "").trim().toLowerCase();
    var chFilter = chanEl.value;
    var revFilter = revEl.value;
    pairsRoot.textContent = "";
    pairNodes = [];

    var shown = 0;
    for (var pi = 0; pi < (data.pairs || []).length; pi += 1) {{
      (function(pair) {{
        var nameA = pair.input_a_name || pair.input_a_id;
        var nameB = pair.input_b_name || pair.input_b_id;
        var nameMatch = !q || (nameA + " " + nameB + " " + pair.pair_id).toLowerCase().indexOf(q) !== -1;

        var evMatch = (pair.evidence || []).some(function(ev) {{
          if (chFilter !== "all" && ev.channel !== chFilter) return false;
          if (revFilter !== "all" && ev.review_status !== revFilter) return false;
          if (!q) return true;
          var hay = [ev.type, ev.channel, ev.field, ev.old, ev.new, ev.explanation].join(" ").toLowerCase();
          return hay.indexOf(q) !== -1;
        }});

        if ((chFilter !== "all" || revFilter !== "all") && !evMatch) return;
        if (q && !nameMatch && !evMatch) return;

        shown += 1;
        var details = el("details", "pair-card");
        var summary = el("summary");
        var left = el("div", "pair-title");
        left.appendChild(el("span", "", nameA + "  ↔  " + nameB));
        left.appendChild(pill("证据 " + (pair.evidence || []).length + " 条", ""));
        if (pair.table_report && pair.table_report.summary && pair.table_report.summary.changed_cells > 0) {{
          left.appendChild(pill("表格变动 " + pair.table_report.summary.changed_cells + " 格", "formula"));
        }}

        var right = el("div", "pair-meta-pills");
        var oi = outcomeInfo(pair.outcome);
        right.appendChild(pill(oi.label, oi.cls));
        right.appendChild(pill(pair.coverage === "COMPLETE" ? "覆盖完整" : "部分覆盖", pair.coverage === "COMPLETE" ? "add" : "gap"));

        summary.appendChild(left);
        summary.appendChild(right);
        details.appendChild(summary);

        var body = el("div", "pair-body");
        details.appendChild(body);

        // Strict lazy DOM & image element mount on open, release immediately on collapse (§6.3 & A13)
        details.addEventListener("toggle", function() {{
          if (!details.open) {{
            body.textContent = "";
            return;
          }}
          mountPairBody(pair, body, chFilter, revFilter, q);
        }});

        pairsRoot.appendChild(details);
        pairNodes.push(details);
      }})(data.pairs[pi]);
    }}

    countEl.textContent = "显示 " + shown + " / " + (data.pairs || []).length + " 组";
    if (shown === 0) {{
      pairsRoot.appendChild(el("div", "card empty-note", "当前筛选条件下没有匹配的文档对。"));
    }}
  }}

  searchEl.addEventListener("input", renderPairsList);
  chanEl.addEventListener("change", renderPairsList);
  revEl.addEventListener("change", renderPairsList);

  function expandAll() {{
    for (var i = 0; i < pairNodes.length; i += 1) {{
      if (!pairNodes[i].open) pairNodes[i].open = true;
    }}
  }}
  function collapseAll() {{
    for (var i = 0; i < pairNodes.length; i += 1) {{
      if (pairNodes[i].open) pairNodes[i].open = false;
    }}
  }}

  document.getElementById("btn-expand-all").addEventListener("click", expandAll);
  document.getElementById("btn-collapse-all").addEventListener("click", collapseAll);
  document.getElementById("btn-print-pdf").addEventListener("click", function() {{
    expandAll();
    window.setTimeout(function() {{ window.print(); }}, 80);
  }});
  window.addEventListener("beforeprint", expandAll);

  renderPairsList();

  // Auto-expand single-pair reports for immediate review, and trigger print if opened via #print
  if (pairNodes.length === 1) {{
    pairNodes[0].open = true;
  }}
  if (window.location.hash === "#print") {{
    expandAll();
    window.setTimeout(function() {{ window.print(); }}, 250);
  }}
}})();
</script>
</body>
</html>
"""
    return doc.encode("utf-8")
