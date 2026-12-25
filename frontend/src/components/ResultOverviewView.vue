<script setup lang="ts">
import { computed, ref, watch } from "vue";
import { api } from "../api/client";
import { groupReviewGaps } from "../gaps";
import type { MatrixPairItem, ResultSummary } from "../types/api";
import ExportReportModal from "./ExportReportModal.vue";
import GapPagePreview from "./GapPagePreview.vue";
import SegmentedControl, { type SegmentOption } from "./ui/SegmentedControl.vue";
import SfIcon from "./ui/SfIcon.vue";

const props = defineProps<{
  projectId: string | null;
  summary: ResultSummary | null;
  pairs: MatrixPairItem[];
}>();

const emit = defineEmits<{
  (e: "inspect-pair", pair: MatrixPairItem): void;
  (e: "go-compare"): void;
}>();

const gapDescriptions = new Map([
  ["MINERU_NO_BODY_WITH_VISIBLE_CONTENT", "页面有可见内容，但未提取到正文，请对照原页。"],
  ["MINERU_UNREADABLE_TABLE", "表格未提取到文字，请核对表内数据。"],
  ["MINERU_TABLE_GRID_REVIEW", "表格行列或续接关系待核，请对照原页检查数值、重复表头和合并单元格。"],
  ["MINERU_IMAGE_OCR_REVIEW", "图片、图表或表格区域已补做 OCR，请对照原图核实识别结果。"],
  ["MINERU_UNREADABLE_REGION", "图片、图表或公式区域未提取到文字，请查看原页。"],
  ["MINERU_SEAL_ONLY", "仅识别到印章，请确认页面是否还有正文。"],
  ["MINERU_SEAL_REVIEW", "印章区域未识别出文字，请对照原图核对印章。"],
  ["MINERU_SEAL_OVERLAP_REVIEW", "印章框与正文区域重叠，请核对被遮挡的文字和数字，留意漏字或混入的章内文字。"],
  ["MINERU_PDF_VISIBILITY_REVIEW", "PDF 含注释对象、不可见文字或乱码，请核对原页显示内容。"],
  ["MINERU_PDF_SIGNATURE_REVIEW", "PDF 含签名字段，请核对签章位置及遮挡内容。未验证签名有效性。"],
  ["MINERU_PDF_STAMP_REVIEW", "PDF 含图章批注，请核对图章和下方文字。"],
  ["MINERU_PDF_FORM_REVIEW", "PDF 含表单控件，请在原文件中核对填写值和勾选状态。"],
  ["MINERU_PDF_ANNOTATION_REVIEW", "PDF 含批注或自定义对象，请核对标记区域和下方文字。"],
  ["MINERU_PDF_LINK_REVIEW", "无法确认链接对画面的影响，请核对链接区域。"],
  ["MINERU_PDF_INVISIBLE_TEXT_REVIEW", "检测到疑似不可见文字，请对照原页和提取文字。"],
  ["MINERU_PDF_GARBLED_TEXT_REVIEW", "PDF 文字层含疑似乱码，请核对特殊字符和数值。"],
  ["MINERU_UNMAPPED_IMAGE", "PDF 中有图片未能对应到文字区块，请核对图片内容。"],
  ["MINERU_TEXT_COVERAGE_REVIEW", "去除空白后，提取字符数不足 PDF 文字层的 90%，请核对表单和正文。"],
  ["MINERU_CONTINUATION_REVIEW", "无法确认段落或表格的续接关系，已保留原页分段，请核对上下文。"],
  ["UNPAIRED_VISUAL_PAGE", "该页在另一侧未找到对应页（疑似新增或删除页），请核对原页。"],
  ["VISUAL_CANDIDATE_UNVERIFIED", "感知指纹相近但像素非完全一致，需人工或暗房确认。"],
  ["VISUAL_ALIGNMENT_UNCERTAIN", "双侧尺寸或版面差异过大，无法自动仿射配准，请并排核对。"],
  ["FORMULA_CACHE_MISSING", "电子表格存在公式单元格缺少缓存计算值（标为 UNKNOWN），请在表格对比中核对公式。"],
]);

type MatrixLens = "list" | "heatmap" | "gallery";
const matrixLens = ref<MatrixLens>("list");
const searchQuery = ref("");
const minSimPct = ref(0);
const sortBy = ref<"score" | "findings" | "name">("score");

const selectedGroup = ref<number | null>(null);
const gapsExpanded = ref(true);

const thumbnails = ref<Record<string, string | null>>({});
const exportModalOpen = ref(false);
const exportNote = ref<string | null>(null);
const exportError = ref<string | null>(null);

const reviewGroups = computed(() => groupReviewGaps(props.summary?.gaps ?? []));
const activeGap = computed(() =>
  selectedGroup.value === null ? null : reviewGroups.value[selectedGroup.value]
);

const isSimilarityResult = computed(() => {
  const m = props.summary?.compare_mode;
  if (m) return m !== "pair_diff" && m !== "folder_pair_diff";
  return props.pairs.some((p) => Boolean(p.metrics && p.metrics.after_deduction));
});

const hasVisualInputs = computed(() => {
  const inputs = props.summary?.inputs;
  if (inputs) {
    return Object.keys(inputs).some((k) => inputs[k].has_visual);
  }
  return props.pairs.some((p) => Boolean(p.metrics && p.metrics.visual_summary));
});

const uniqueDocs = computed(() => {
  const map = new Map<string, { id: string; name: string; format: string }>();
  for (let i = 0; i < props.pairs.length; i += 1) {
    const p = props.pairs[i];
    if (!map.has(p.input_a_id)) {
      map.set(p.input_a_id, {
        id: p.input_a_id,
        name: resolveInputName(p.input_a_id, p.input_a_name),
        format: p.input_a_format || "",
      });
    }
    if (!map.has(p.input_b_id)) {
      map.set(p.input_b_id, {
        id: p.input_b_id,
        name: resolveInputName(p.input_b_id, p.input_b_name),
        format: p.input_b_format || "",
      });
    }
  }
  return Array.from(map.values());
});

const lensOptions = computed<SegmentOption[]>(() => {
  const opts: SegmentOption[] = [{ value: "list", label: "列表排行", icon: "list" }];
  if (uniqueDocs.value.length >= 2 && props.pairs.length >= 2) {
    opts.push({ value: "heatmap", label: "N×N 热力矩阵", icon: "grid" });
  }
  if (hasVisualInputs.value) {
    opts.push({ value: "gallery", label: "视觉画廊", icon: "image" });
  }
  return opts;
});

function resolveInputName(inputId?: string | null, fallback?: string): string {
  if (!inputId) return "";
  if (fallback && fallback !== inputId) return fallback;
  const info = props.summary?.inputs?.[inputId];
  if (info && info.display_name) return info.display_name;
  if (props.pairs.length === 1) {
    if (inputId === props.pairs[0].input_a_id) return props.pairs[0].input_a_name || "A 侧";
    if (inputId === props.pairs[0].input_b_id) return props.pairs[0].input_b_name || "B 侧";
  }
  return inputId;
}

function pairTextAfterScore(p: MatrixPairItem): number {
  const after = p.metrics?.after_deduction;
  return after && typeof after.coverage_a === "number" && typeof after.coverage_b === "number"
    ? Math.max(after.coverage_a, after.coverage_b)
    : 0;
}

function pairTextBeforeScore(p: MatrixPairItem): number {
  const before = p.metrics?.before_deduction;
  return before && typeof before.coverage_a === "number" && typeof before.coverage_b === "number"
    ? Math.max(before.coverage_a, before.coverage_b)
    : pairTextAfterScore(p);
}

function pairExcludedChars(p: MatrixPairItem): number {
  const a = typeof p.metrics?.template_excluded_chars_a === "number" ? p.metrics.template_excluded_chars_a : 0;
  const b = typeof p.metrics?.template_excluded_chars_b === "number" ? p.metrics.template_excluded_chars_b : 0;
  return a + b;
}

function hasDeductionEffect(p: MatrixPairItem): boolean {
  return pairExcludedChars(p) > 0 || Math.abs(pairTextBeforeScore(p) - pairTextAfterScore(p)) >= 0.001;
}

function confidenceMeta(conf: string): { cls: string; label: string } {
  if (conf === "high") return { cls: "del", label: "高显著" };
  if (conf === "medium") return { cls: "mod", label: "中参考" };
  return { cls: "neutral", label: "提示" };
}

function pairSimilarityScore(p: MatrixPairItem): number {
  const textMax = pairTextAfterScore(p);
  const visMax = p.metrics?.visual_summary?.max_similarity ?? 0;
  return Math.max(textMax, visMax);
}

function pairDiffTotal(p: MatrixPairItem): number {
  if (typeof p.evidence_count === "number") return p.evidence_count;
  const ev = p.metrics?.unique_events;
  if (!ev) return 0;
  return (
    (ev.DIFF_ADD || 0) + (ev.DIFF_DEL || 0) + (ev.DIFF_MOD || 0) + (ev.DIFF_MOVE || 0)
  );
}

function diffSummaryText(p: MatrixPairItem): string {
  const parts: string[] = [];
  const ev = p.metrics?.unique_events;
  if (ev) {
    if (ev.DIFF_ADD) parts.push(`新增 ${ev.DIFF_ADD}`);
    if (ev.DIFF_DEL) parts.push(`删除 ${ev.DIFF_DEL}`);
    if (ev.DIFF_MOD) parts.push(`修改 ${ev.DIFF_MOD}`);
    if (ev.DIFF_MOVE) parts.push(`移动 ${ev.DIFF_MOVE}`);
  }
  const vis = p.metrics?.visual_summary;
  if (vis && vis.diff_pages) parts.push(`视觉差异 ${vis.diff_pages} 页`);
  if (vis && vis.used_dp_alignment) parts.push("已感知页对齐");
  const tbl = p.metrics?.table_summary;
  if (tbl) {
    if (tbl.changed_cells) parts.push(`变动格 ${tbl.changed_cells}`);
    if (tbl.formula_only_changes) parts.push(`公式变动 ${tbl.formula_only_changes}`);
    if (tbl.added_rows) parts.push(`增行 ${tbl.added_rows}`);
    if (tbl.deleted_rows) parts.push(`删行 ${tbl.deleted_rows}`);
  }
  return parts.length ? parts.join(" · ") : p.outcome === "NO_CHANGE_FOUND" ? "完全一致" : "—";
}

function outcomeMeta(outcome: string): { cls: string; label: string } {
  switch (outcome) {
    case "CHANGES_FOUND":
      return { cls: "mod", label: "发现差异" };
    case "NO_CHANGE_FOUND":
      return { cls: "add", label: "无变化" };
    case "MATCHES_FOUND":
      return { cls: "del", label: "存在重复" };
    case "NO_MATCH_FOUND":
      return { cls: "add", label: "未见重复" };
    case "INCONCLUSIVE":
      return { cls: "gap", label: "待人工复核" };
    default:
      return { cls: "neutral", label: outcome };
  }
}

const coveragePct = computed(() => {
  if (!props.summary || !props.summary.selected_units) return 0;
  return Math.round((props.summary.fully_checked_units / props.summary.selected_units) * 100);
});

const filteredPairs = computed(() => {
  const q = searchQuery.value.trim().toLowerCase();
  const minRatio = minSimPct.value / 100;
  const list = props.pairs.filter((p) => {
    if (isSimilarityResult.value && pairSimilarityScore(p) < minRatio) return false;
    if (!q) return true;
    const aName = resolveInputName(p.input_a_id, p.input_a_name).toLowerCase();
    const bName = resolveInputName(p.input_b_id, p.input_b_name).toLowerCase();
    return aName.indexOf(q) !== -1 || bName.indexOf(q) !== -1;
  });

  return list.slice().sort((x, y) => {
    if (sortBy.value === "name") {
      return resolveInputName(x.input_a_id, x.input_a_name).localeCompare(
        resolveInputName(y.input_a_id, y.input_a_name)
      );
    }
    if (sortBy.value === "findings") {
      return pairDiffTotal(y) - pairDiffTotal(x);
    }
    if (isSimilarityResult.value) {
      return pairSimilarityScore(y) - pairSimilarityScore(x);
    }
    return pairDiffTotal(y) - pairDiffTotal(x);
  });
});

// Heatmap lookup
const pairLookup = computed(() => {
  const map = new Map<string, MatrixPairItem>();
  for (let i = 0; i < props.pairs.length; i += 1) {
    const p = props.pairs[i];
    map.set(`${p.input_a_id}::${p.input_b_id}`, p);
    if (p.is_undirected) {
      map.set(`${p.input_b_id}::${p.input_a_id}`, p);
    }
  }
  return map;
});

function heatCellStyle(pair: MatrixPairItem | undefined): Record<string, string> {
  if (!pair) return {};
  if (isSimilarityResult.value) {
    const score = pairSimilarityScore(pair);
    if (score >= 0.99) {
      return { background: "rgba(255, 59, 48, 0.86)", color: "#ffffff", borderColor: "transparent" };
    }
    if (score >= 0.90) {
      return { background: "rgba(255, 149, 0, 0.78)", color: "#ffffff", borderColor: "transparent" };
    }
    if (score >= 0.75) {
      return { background: "rgba(0, 113, 227, 0.24)", color: "var(--ink-primary)" };
    }
    if (score > 0.01) {
      return { background: "rgba(0, 113, 227, 0.10)", color: "var(--ink-secondary)" };
    }
    return {};
  }
  const diffRatio = Math.min(1, pairDiffTotal(pair) / 12);
  if (diffRatio <= 0.01) return {};
  return {
    background: `rgba(255, 149, 0, ${(0.16 + diffRatio * 0.56).toFixed(2)})`,
    color: diffRatio > 0.6 ? "#ffffff" : "var(--ink-primary)",
  };
}

async function ensureThumbnails() {
  if (!props.projectId || !props.summary) return;
  const ids = uniqueDocs.value.map((d) => d.id);
  for (let i = 0; i < ids.length; i += 1) {
    const id = ids[i];
    if (Object.prototype.hasOwnProperty.call(thumbnails.value, id)) continue;
    thumbnails.value = { ...thumbnails.value, [id]: null };
    try {
      const res = await api.getInputThumbnail(props.projectId, props.summary.result_id, id);
      thumbnails.value = { ...thumbnails.value, [id]: res.thumbnail_data_uri };
    } catch {
      thumbnails.value = { ...thumbnails.value, [id]: null };
    }
  }
}

watch(matrixLens, (lens) => {
  if (lens === "gallery") void ensureThumbnails();
});
</script>

<template>
  <section v-if="!summary" class="surface empty-state">
    <div class="empty-icon-wrap">
      <SfIcon name="grid" :size="24" />
    </div>
    <h2 class="empty-title">暂无核查结果</h2>
    <p class="empty-desc">
      在「快速比对」拖入文件启动离线核查，或点击左侧「最近比对记录」恢复任一历史结果。
    </p>
    <button type="button" class="btn primary" @click="emit('go-compare')">前往快速比对</button>
  </section>

  <div v-else style="display: flex; flex-direction: column; gap: 18px">
    <!-- Executive Header -->
    <div class="page-header">
      <div>
        <div class="row" style="gap: 10px; margin-bottom: 4px">
          <h1 class="page-title">结果概览与矩阵</h1>
          <span class="pill" :class="outcomeMeta(summary.outcome).cls">
            {{ outcomeMeta(summary.outcome).label }}
          </span>
          <span
            v-if="summary.actual_backend && summary.actual_backend.ocr_engine === 'mineru'"
            class="pill neutral"
            :title="
              summary.actual_backend.adapter
                ? `执行设备: ${summary.actual_backend.adapter}`
                : undefined
            "
          >
            MinerU {{ summary.actual_backend.mineru }} · {{ summary.actual_backend.tier }}
            <template v-if="summary.actual_backend.device">
              ·
              {{
                summary.actual_backend.device === "gpu"
                  ? `GPU (${(summary.actual_backend.provider || summary.actual_backend.small_backend || "gpu").toUpperCase()})`
                  : "CPU"
              }}
            </template>
            <template v-if="(summary.actual_backend.native_fast_path_pages || 0) > 0">
              · 快通 {{ summary.actual_backend.native_fast_path_pages }} 页
            </template>
            <template v-if="(summary.actual_backend.table_upgraded_pages || 0) > 0">
              · 升档 {{ summary.actual_backend.table_upgraded_pages }} 页
            </template>
          </span>
          <span
            v-if="summary.visual_index_stats && summary.visual_index_stats.indexed_pages > 0"
            class="pill accent tabular"
            :title="`MIH 索引策略 ${summary.visual_index_stats.strategy} · 建库 ${summary.visual_index_stats.build_ms}ms · 检索 ${summary.visual_index_stats.query_ms}ms`"
          >
            MIH 索引 · {{ summary.visual_index_stats.indexed_pages }} 页 · 剪枝
            {{ (summary.visual_index_stats.pruning_ratio * 100).toFixed(1) }}% ·
            {{ (summary.visual_index_stats.build_ms + summary.visual_index_stats.query_ms).toFixed(1) }} ms
          </span>
        </div>
        <p class="page-subtitle tabular">
          已完整核查 {{ summary.fully_checked_units }} / {{ summary.selected_units }} 单元（{{ coveragePct }}%）·
          共 {{ pairs.length }} 组比对关系
        </p>
      </div>

      <div class="row">
        <button
          v-if="pairs.length === 1"
          type="button"
          class="btn primary"
          @click="emit('inspect-pair', pairs[0])"
        >
          <SfIcon name="split" :size="14" />
          <span>进入双栏审阅</span>
        </button>

        <button type="button" class="btn" @click="exportModalOpen = true">
          <SfIcon name="download" :size="14" />
          <span>导出离线报告</span>
        </button>
      </div>
    </div>

    <!-- Coverage Bar -->
    <div class="surface-compact coverage-strip">
      <div class="coverage-head">
        <span style="font-weight: 600">覆盖完整度</span>
        <span class="tabular" style="font-weight: 600">
          {{ summary.fully_checked_units }} / {{ summary.selected_units }} 单元（{{ coveragePct }}%）
        </span>
      </div>
      <div class="coverage-track">
        <div
          class="coverage-fill"
          :class="{ complete: summary.coverage === 'COMPLETE' }"
          :style="{ width: `${coveragePct}%` }"
        />
      </div>
    </div>

    <div v-if="exportError" class="banner error" role="alert">
      <SfIcon name="alert" :size="16" />
      <span>{{ exportError }}</span>
    </div>
    <div v-else-if="exportNote" class="banner info">
      <SfIcon name="check-circle" :size="16" />
      <span>{{ exportNote }}</span>
    </div>

    <!-- Gaps & Unpaired Warnings (Always Surfaced First) -->
    <section
      v-if="
        summary.gaps.length ||
        summary.pending_pairings.length ||
        summary.unpaired_old.length ||
        summary.unpaired_new.length
      "
      class="surface"
    >
      <div class="section-head" style="margin-bottom: 10px">
        <h2 class="section-title">
          <SfIcon name="alert" :size="16" style="color: var(--gap-ink)" />
          <span>待核范围与覆盖缺口</span>
          <span class="pill gap tabular">{{ summary.gaps.length }} 项</span>
        </h2>
        <button type="button" class="btn sm ghost" @click="gapsExpanded = !gapsExpanded">
          {{ gapsExpanded ? "收起清单" : "展开清单" }}
        </button>
      </div>

      <template v-if="gapsExpanded">
        <ul v-if="reviewGroups.length" class="gap-list">
          <li v-for="(g, i) in reviewGroups" :key="i" class="gap-row">
            <button
              v-if="projectId && g.input_id && g.count && g.reason.startsWith('MINERU_')"
              type="button"
              class="btn sm tinted"
              :aria-expanded="selectedGroup === i"
              @click="selectedGroup = selectedGroup === i ? null : i"
            >
              {{ selectedGroup === i ? "收起原页" : "核对原页" }}
            </button>
            <div class="gap-text">
              <strong>
                {{ resolveInputName(g.input_id) }}
                <span v-if="g.range" class="tabular"> · 第 {{ g.range }} 页</span>
              </strong>
              <span v-if="g.count > 1" class="muted tabular">（共 {{ g.count }} 页）</span>
              <span v-if="g.layout.count" class="pill neutral tabular" style="margin-left: 6px">
                同位置 {{ g.layout.count }} 组 · 同画面 {{ g.match.count }} 组
              </span>
              <span class="secondary-text" style="margin-left: 6px">
                {{ gapDescriptions.get(g.reason) || g.reason }}
              </span>
            </div>
          </li>
        </ul>

        <GapPagePreview
          v-if="projectId && activeGap && activeGap.input_id"
          :key="`${summary.result_id}/${selectedGroup}`"
          :project-id="projectId"
          :result-id="summary.result_id"
          :input-id="activeGap.input_id"
          :pages="activeGap.pages"
          :layout="activeGap.layout"
          :match="activeGap.match"
          :reason="activeGap.reason"
          :description="gapDescriptions.get(activeGap.reason) || activeGap.reason"
          @close="selectedGroup = null"
        />

        <div
          v-if="summary.pending_pairings.length || summary.unpaired_old.length || summary.unpaired_new.length"
          class="split-2"
          style="margin-top: 12px"
        >
          <div class="surface-well">
            <div style="font-weight: 600; margin-bottom: 6px">
              仅旧版 / 待确认（{{ summary.unpaired_old.length + summary.pending_pairings.length }}）
            </div>
            <ul class="compact-list mono">
              <li v-for="u in summary.unpaired_old" :key="u.project_file_id">
                仅旧版：{{ u.original_relpath }}
              </li>
              <li v-for="p in summary.pending_pairings" :key="p.old_file_id + p.new_file_id">
                待确认：{{ p.old_relpath }} ↔ {{ p.new_relpath }}
              </li>
            </ul>
          </div>
          <div class="surface-well">
            <div style="font-weight: 600; margin-bottom: 6px">
              仅新版文件（{{ summary.unpaired_new.length }}）
            </div>
            <ul class="compact-list mono">
              <li v-for="u in summary.unpaired_new" :key="u.project_file_id">
                {{ u.original_relpath }}
              </li>
            </ul>
          </div>
        </div>
      </template>
    </section>

    <!-- Document Provenance / Metadata Clues -->
    <section v-if="summary.metadata_clues && summary.metadata_clues.length" class="surface">
      <div class="section-head">
        <h2 class="section-title">
          <span>文档属性与同源线索</span>
          <span class="pill mod tabular">{{ summary.metadata_clues.length }} 项</span>
        </h2>
        <span class="muted">基于文件内置元数据自动核验（辅助参考，不替代正文证据）</span>
      </div>
      <div style="overflow-x: auto">
        <table class="apple-table">
          <thead>
            <tr>
              <th>显著度</th>
              <th>线索类型</th>
              <th>一致属性值</th>
              <th>涉及文档</th>
              <th>说明</th>
            </tr>
          </thead>
          <tbody>
            <tr v-for="(clue, ci) in summary.metadata_clues" :key="ci">
              <td>
                <span class="pill" :class="confidenceMeta(clue.confidence).cls">
                  {{ confidenceMeta(clue.confidence).label }}
                </span>
              </td>
              <td style="font-weight: 500">{{ clue.label }}</td>
              <td class="mono">{{ clue.value }}</td>
              <td>
                <div class="row" style="gap: 4px">
                  <span v-for="id in clue.doc_ids" :key="id" class="pill neutral">
                    {{ resolveInputName(id) }}
                  </span>
                </div>
              </td>
              <td class="secondary-text">{{ clue.explanation }}</td>
            </tr>
          </tbody>
        </table>
      </div>
    </section>

    <!-- Shared Abnormal Cluster Groups (NvN) -->
    <section v-if="summary.shared_groups.length" class="surface">
      <div class="section-head">
        <h2 class="section-title">批内多份共享异常群体</h2>
        <span class="muted">高频降权仍保留复核线索</span>
      </div>
      <div style="overflow-x: auto">
        <table class="apple-table">
          <thead>
            <tr>
              <th>涉及份数</th>
              <th>IDF 权重</th>
              <th>相关文件</th>
              <th>共享锚点片段</th>
            </tr>
          </thead>
          <tbody>
            <tr v-for="(g, i) in summary.shared_groups" :key="i">
              <td class="tabular" style="font-weight: 600">{{ g.df }} 份</td>
              <td class="tabular muted">{{ g.idf_weight }}</td>
              <td>
                <div class="row" style="gap: 4px">
                  <span v-for="id in g.doc_ids" :key="id" class="pill neutral">
                    {{ resolveInputName(id) }}
                  </span>
                </div>
              </td>
              <td class="secondary-text">{{ g.snippet }}</td>
            </tr>
          </tbody>
        </table>
      </div>
    </section>

    <!-- Interactive Matrix / Heatmap / Visual Gallery -->
    <section class="surface">
      <div class="section-head">
        <div class="row">
          <h2 class="section-title">比对矩阵</h2>
          <SegmentedControl
            v-if="lensOptions.length > 1"
            :model-value="matrixLens"
            :options="lensOptions"
            size="sm"
            aria-label="矩阵视图切换"
            @update:model-value="(v) => (matrixLens = v as MatrixLens)"
          />
        </div>

        <div class="row">
          <div class="search-box">
            <SfIcon name="search" :size="13" style="color: var(--ink-tertiary)" />
            <input
              id="matrix-search-input"
              name="matrix_search"
              v-model="searchQuery"
              class="search-input"
              placeholder="筛选文件名…"
              aria-label="筛选文件名"
            />
          </div>

          <label v-if="isSimilarityResult" class="row-nowrap muted" for="matrix-min-sim" style="font-size: 12px">
            <span>相似度 ≥ {{ minSimPct }}%</span>
            <input id="matrix-min-sim" name="matrix_min_sim" v-model.number="minSimPct" type="range" min="0" max="100" step="5" style="width: 84px" />
          </label>

          <select id="matrix-sort-by" name="matrix_sort_by" v-model="sortBy" class="select" aria-label="排序方式" style="min-height: 31px; font-size: 12px">
            <option value="score">{{ isSimilarityResult ? "按相似度降序" : "按差异数降序" }}</option>
            <option value="findings">按证据数降序</option>
            <option value="name">按文件名排序</option>
          </select>
        </div>
      </div>

      <!-- View 1: Ranked List -->
      <div v-if="matrixLens === 'list'" style="overflow-x: auto">
        <table v-if="filteredPairs.length" class="apple-table">
          <thead>
            <tr>
              <th>文档 / 图像对</th>
              <th>结论与覆盖</th>
              <th>{{ isSimilarityResult ? "最高相似度（文本 / 视觉）" : "差异概览" }}</th>
              <th style="width: 128px; text-align: right">审阅</th>
            </tr>
          </thead>
          <tbody>
            <tr
              v-for="p in filteredPairs"
              :key="p.pair_id"
              style="cursor: pointer"
              @click="emit('inspect-pair', p)"
            >
              <td>
                <div class="pair-names">
                  <span class="pair-file">{{ resolveInputName(p.input_a_id, p.input_a_name) }}</span>
                  <span class="muted">↔</span>
                  <span class="pair-file">{{ resolveInputName(p.input_b_id, p.input_b_name) }}</span>
                </div>
                <div class="row" style="gap: 6px; margin-top: 4px">
                  <span v-if="p.input_a_format" class="pill neutral" style="font-size: 10.5px">
                    {{ p.input_a_format.toUpperCase() }}
                    <template v-if="p.input_b_format && p.input_b_format !== p.input_a_format">
                      ↔ {{ p.input_b_format.toUpperCase() }}
                    </template>
                  </span>
                  <span v-if="p.input_a_units || p.input_b_units" class="muted tabular" style="font-size: 11.5px">
                    {{ p.input_a_units || 1 }} 页 vs {{ p.input_b_units || 1 }} 页
                  </span>
                  <span v-if="typeof p.evidence_count === 'number'" class="muted tabular" style="font-size: 11.5px">
                    · {{ p.evidence_count }} 条证据
                  </span>
                </div>
              </td>
              <td>
                <div class="row" style="gap: 6px">
                  <span class="pill" :class="outcomeMeta(p.outcome).cls">
                    {{ outcomeMeta(p.outcome).label }}
                  </span>
                  <span class="pill" :class="p.coverage === 'COMPLETE' ? 'add' : 'gap'">
                    {{ p.fully_checked_units }}/{{ p.selected_units }}
                  </span>
                </div>
              </td>
              <td>
                <template v-if="isSimilarityResult">
                  <div class="sim-bar-wrap">
                    <div class="sim-bar-track">
                      <div
                        class="sim-bar-fill"
                        :style="{ width: `${Math.round(pairSimilarityScore(p) * 100)}%` }"
                      />
                    </div>
                    <span class="tabular" style="font-weight: 600; min-width: 48px">
                      {{ (pairSimilarityScore(p) * 100).toFixed(1) }}%
                    </span>
                  </div>
                  <div
                    v-if="hasDeductionEffect(p)"
                    class="muted tabular"
                    style="font-size: 11px; margin-top: 3px"
                  >
                    扣除前 {{ (pairTextBeforeScore(p) * 100).toFixed(1) }}% → 净重合
                    {{ (pairTextAfterScore(p) * 100).toFixed(1) }}%
                    <template v-if="pairExcludedChars(p) > 0">
                      · 已扣基准 {{ pairExcludedChars(p) }} 字
                    </template>
                  </div>
                </template>
                <template v-else>
                  <span class="secondary-text tabular">{{ diffSummaryText(p) }}</span>
                </template>
              </td>
              <td style="text-align: right" @click.stop>
                <button type="button" class="btn sm primary" @click="emit('inspect-pair', p)">
                  <span>双栏审阅</span>
                  <SfIcon name="chevron-right" :size="12" />
                </button>
              </td>
            </tr>
          </tbody>
        </table>
        <div v-else class="empty-state" style="padding: 36px 16px">
          <div class="muted">当前筛选条件下无匹配文档对。</div>
        </div>
      </div>

      <!-- View 2: N x N Heatmap Matrix -->
      <div v-else-if="matrixLens === 'heatmap'" class="heatmap-scroll">
        <table class="heatmap-table">
          <thead>
            <tr>
              <th class="heat-corner">文件</th>
              <th v-for="col in uniqueDocs" :key="col.id" class="heat-col-head" :title="col.name">
                <span>{{ col.name }}</span>
              </th>
            </tr>
          </thead>
          <tbody>
            <tr v-for="row in uniqueDocs" :key="row.id">
              <th class="heat-row-head" :title="row.name">{{ row.name }}</th>
              <td v-for="col in uniqueDocs" :key="col.id" class="heat-cell-td">
                <div v-if="row.id === col.id" class="heat-diag">—</div>
                <button
                  v-else-if="pairLookup.get(`${row.id}::${col.id}`)"
                  type="button"
                  class="heat-cell tabular"
                  :style="heatCellStyle(pairLookup.get(`${row.id}::${col.id}`))"
                  :title="`${row.name} ↔ ${col.name}`"
                  @click="emit('inspect-pair', pairLookup.get(`${row.id}::${col.id}`)!)"
                >
                  <template v-if="isSimilarityResult">
                    {{ (pairSimilarityScore(pairLookup.get(`${row.id}::${col.id}`)!) * 100).toFixed(0) }}%
                  </template>
                  <template v-else>
                    {{ pairDiffTotal(pairLookup.get(`${row.id}::${col.id}`)!) }}
                  </template>
                </button>
                <div v-else class="heat-empty">·</div>
              </td>
            </tr>
          </tbody>
        </table>
      </div>

      <!-- View 3: Visual Cluster Gallery -->
      <div v-else style="display: flex; flex-direction: column; gap: 16px">
        <div v-if="summary.visual_clusters && summary.visual_clusters.length" class="cluster-section">
          <div class="row" style="justify-content: space-between; margin-bottom: 10px">
            <strong style="font-size: 13.5px">
              相似图片聚簇（共 {{ summary.visual_clusters.length }} 组）
            </strong>
            <span class="muted">按连通分量自动归组重复与近似图像</span>
          </div>
          <div class="cluster-list">
            <div v-for="cls in summary.visual_clusters" :key="cls.cluster_id" class="cluster-card">
              <div class="row" style="justify-content: space-between; margin-bottom: 8px">
                <div class="row" style="gap: 6px">
                  <span class="pill" :class="cls.exact_only ? 'del' : 'mod'">
                    {{ cls.exact_only ? "精确重复簇" : "高度相似簇" }}
                  </span>
                  <span class="pill neutral tabular">{{ cls.size }} 张</span>
                </div>
                <span class="muted tabular">最低相似度 {{ (cls.min_similarity * 100).toFixed(1) }}%</span>
              </div>
              <div class="cluster-strip">
                <div v-for="id in cls.input_ids" :key="id" class="cluster-item">
                  <img v-if="thumbnails[id]" :src="thumbnails[id]!" :alt="resolveInputName(id)" />
                  <div v-else class="cluster-placeholder">
                    <SfIcon name="image" :size="16" />
                  </div>
                  <span class="cluster-name" :title="resolveInputName(id)">{{ resolveInputName(id) }}</span>
                </div>
              </div>
            </div>
          </div>
        </div>

        <div class="gallery-grid">
          <article
            v-for="p in filteredPairs"
            :key="p.pair_id"
            class="gallery-card"
            @click="emit('inspect-pair', p)"
          >
            <div class="gallery-thumbs">
              <div class="thumb-slot">
                <img
                  v-if="thumbnails[p.input_a_id]"
                  :src="thumbnails[p.input_a_id]!"
                  :alt="resolveInputName(p.input_a_id, p.input_a_name)"
                />
                <div v-else class="thumb-placeholder">
                  <SfIcon name="image" :size="20" />
                </div>
                <span class="thumb-label">{{ resolveInputName(p.input_a_id, p.input_a_name) }}</span>
              </div>
              <div class="thumb-slot">
                <img
                  v-if="thumbnails[p.input_b_id]"
                  :src="thumbnails[p.input_b_id]!"
                  :alt="resolveInputName(p.input_b_id, p.input_b_name)"
                />
                <div v-else class="thumb-placeholder">
                  <SfIcon name="image" :size="20" />
                </div>
                <span class="thumb-label">{{ resolveInputName(p.input_b_id, p.input_b_name) }}</span>
              </div>
            </div>
            <div class="gallery-foot">
              <span class="pill" :class="outcomeMeta(p.outcome).cls">
                {{ outcomeMeta(p.outcome).label }}
              </span>
              <span class="tabular" style="font-weight: 600; font-size: 13px">
                <template v-if="isSimilarityResult">
                  {{ (pairSimilarityScore(p) * 100).toFixed(1) }}% 相似
                </template>
                <template v-else>
                  {{ diffSummaryText(p) }}
                </template>
              </span>
            </div>
          </article>
        </div>
      </div>
    </section>

    <!-- Unified Offline Export Modal -->
    <ExportReportModal
      :open="exportModalOpen"
      :project-id="projectId"
      :result-id="summary ? summary.result_id : null"
      :pairs="pairs"
      @close="exportModalOpen = false"
      @exported="(note) => (exportNote = note)"
    />
  </div>
</template>

<style scoped>
.coverage-strip {
  display: flex;
  flex-direction: column;
  gap: 8px;
}

.coverage-head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  font-size: 13px;
}

.coverage-track {
  height: 7px;
  border-radius: 999px;
  background: var(--bg-well);
  overflow: hidden;
}

.coverage-fill {
  height: 100%;
  border-radius: 999px;
  background: #ff9500;
  transition: width 320ms var(--ease-apple);
}

.coverage-fill.complete {
  background: var(--diff-add-ink);
}

.gap-list {
  list-style: none;
  margin: 0;
  padding: 0;
  max-height: 36vh;
  overflow-y: auto;
  display: flex;
  flex-direction: column;
  gap: 8px;
}

.gap-row {
  display: flex;
  align-items: flex-start;
  gap: 10px;
  padding: 8px 10px;
  border-radius: var(--radius-sm);
  background: var(--bg-well-subtle);
  font-size: 13px;
}

.gap-text {
  flex: 1;
  min-width: 0;
  line-height: 1.5;
  overflow-wrap: anywhere;
}

.compact-list {
  margin: 0;
  padding-left: 18px;
  font-size: 12px;
  line-height: 1.7;
  color: var(--ink-secondary);
}

.search-box {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  padding: 0 10px;
  height: 31px;
  border-radius: var(--radius-sm);
  border: 1px solid var(--border-hairline);
  background: var(--bg-well-subtle);
}

.search-input {
  border: none;
  background: transparent;
  color: var(--ink-primary);
  font-size: 12.5px;
  width: 140px;
  outline: none;
}

.pair-names {
  display: flex;
  align-items: center;
  gap: 7px;
  flex-wrap: wrap;
}

.pair-file {
  font-weight: 600;
  color: var(--ink-primary);
}

.sim-bar-wrap {
  display: flex;
  align-items: center;
  gap: 10px;
}

.sim-bar-track {
  width: 110px;
  height: 6px;
  border-radius: 999px;
  background: var(--bg-well);
  overflow: hidden;
}

.sim-bar-fill {
  height: 100%;
  border-radius: 999px;
  background: var(--accent);
}

.heatmap-scroll {
  overflow-x: auto;
}

.heatmap-table {
  border-collapse: separate;
  border-spacing: 4px;
  width: 100%;
}

.heat-corner,
.heat-col-head,
.heat-row-head {
  font-size: 12px;
  font-weight: 600;
  color: var(--ink-secondary);
  padding: 6px 8px;
  text-align: left;
  max-width: 150px;
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
}

.heat-col-head {
  text-align: center;
}

.heat-cell-td {
  padding: 0;
  text-align: center;
}

.heat-cell {
  appearance: none;
  border: 1px solid var(--border-subtle);
  background: var(--bg-well-subtle);
  color: var(--ink-primary);
  width: 100%;
  min-width: 62px;
  height: 40px;
  border-radius: 8px;
  font-size: 12.5px;
  font-weight: 600;
  cursor: pointer;
  transition: transform 120ms ease, box-shadow 120ms ease;
}

.heat-cell:hover {
  transform: scale(1.04);
  box-shadow: var(--shadow-sm);
}

.heat-diag,
.heat-empty {
  height: 40px;
  display: flex;
  align-items: center;
  justify-content: center;
  color: var(--ink-tertiary);
  background: var(--bg-well-subtle);
  border-radius: 8px;
  opacity: 0.45;
}

.gallery-grid {
  display: grid;
  grid-template-columns: repeat(auto-fill, minmax(300px, 1fr));
  gap: 14px;
}

.gallery-card {
  border: 1px solid var(--border-hairline);
  border-radius: var(--radius-md);
  background: var(--bg-well-subtle);
  overflow: hidden;
  cursor: pointer;
  transition: transform 160ms var(--ease-apple), box-shadow 160ms ease, border-color 160ms ease;
}

.gallery-card:hover {
  transform: translateY(-2px);
  box-shadow: var(--shadow-md);
  border-color: var(--accent);
}

.gallery-thumbs {
  display: grid;
  grid-template-columns: 1fr 1fr;
  gap: 1px;
  background: var(--border-hairline);
}

.thumb-slot {
  background: var(--bg-surface);
  padding: 10px;
  display: flex;
  flex-direction: column;
  align-items: center;
  gap: 6px;
}

.thumb-slot img {
  width: 100%;
  height: 132px;
  object-fit: contain;
  border-radius: 6px;
  background: var(--bg-well-subtle);
}

.thumb-placeholder {
  width: 100%;
  height: 132px;
  border-radius: 6px;
  background: var(--bg-well-subtle);
  color: var(--ink-tertiary);
  display: flex;
  align-items: center;
  justify-content: center;
}

.thumb-label {
  font-size: 11.5px;
  font-weight: 500;
  color: var(--ink-secondary);
  max-width: 100%;
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
}

.gallery-foot {
  padding: 10px 12px;
  background: var(--bg-surface);
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
}

.cluster-list {
  display: flex;
  flex-direction: column;
  gap: 10px;
}

.cluster-card {
  border: 1px solid var(--border-hairline);
  border-radius: var(--radius-md);
  background: var(--bg-well-subtle);
  padding: 12px 14px;
}

.cluster-strip {
  display: flex;
  gap: 10px;
  overflow-x: auto;
  padding-bottom: 2px;
}

.cluster-item {
  width: 108px;
  flex-shrink: 0;
  background: var(--bg-surface);
  border: 1px solid var(--border-subtle);
  border-radius: 8px;
  padding: 6px;
  display: flex;
  flex-direction: column;
  align-items: center;
  gap: 5px;
}

.cluster-item img {
  width: 94px;
  height: 76px;
  object-fit: contain;
  border-radius: 5px;
  background: var(--bg-well-subtle);
}

.cluster-placeholder {
  width: 94px;
  height: 76px;
  border-radius: 5px;
  background: var(--bg-well-subtle);
  color: var(--ink-tertiary);
  display: flex;
  align-items: center;
  justify-content: center;
}

.cluster-name {
  font-size: 11px;
  color: var(--ink-secondary);
  max-width: 100%;
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
}
</style>
