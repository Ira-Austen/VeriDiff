<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, ref, watch } from "vue";
import { ApiClientError, api } from "../api/client";
import type {
  EvidenceItem,
  MatrixPairItem,
  PairDocumentResponse,
  PairEvidenceResponse,
  PairTablesResponse,
  ResultSummary,
  ReviewStatus,
} from "../types/api";
import { computeInlineDiff } from "../utils/diffHighlight";
import ExportReportModal from "./ExportReportModal.vue";
import FullTextDiffPane from "./FullTextDiffPane.vue";
import TableDiffPane from "./TableDiffPane.vue";
import VisualCurtainInspector from "./VisualCurtainInspector.vue";
import SegmentedControl, { type SegmentOption } from "./ui/SegmentedControl.vue";
import SfIcon from "./ui/SfIcon.vue";

const props = defineProps<{
  projectId: string;
  resultId: string;
  pair: MatrixPairItem | null;
  summary: ResultSummary | null;
}>();

const emit = defineEmits<{
  (e: "back-overview"): void;
}>();

type ReviewerLens = "text_diff" | "table_diff" | "visual" | "evidence";

const activeLens = ref<ReviewerLens>("text_diff");
const evidenceResp = ref<PairEvidenceResponse | null>(null);
const documentResp = ref<PairDocumentResponse | null>(null);
const tablesResp = ref<PairTablesResponse | null>(null);
const tableAlignMode = ref<"auto" | "sequence" | "key">("auto");
const tableKeyCol = ref<number | null>(null);
const loadingTables = ref(false);
const activeEvidenceId = ref<string | null>(null);
const channelFilter = ref<string>("all");
const showHeaderFooter = ref(true);
const commentDrafts = ref<Record<string, string>>({});
const pageA = ref(1);
const pageB = ref(1);
const errorMsg = ref<string | null>(null);
const exportNote = ref<string | null>(null);
const loading = ref(false);
const loadingDoc = ref(false);
const exportModalOpen = ref(false);

const fullTextRef = ref<InstanceType<typeof FullTextDiffPane> | null>(null);

const filteredEvidence = computed(() => {
  const list = evidenceResp.value?.evidence ?? [];
  return list.filter((e) => {
    if (!showHeaderFooter.value && e.channel === "header_footer") return false;
    if (channelFilter.value !== "all" && e.channel !== channelFilter.value) return false;
    return true;
  });
});

const activeEvidenceIndex = computed(() =>
  filteredEvidence.value.findIndex((ev) => ev.evidence_id === activeEvidenceId.value)
);

const activeEvidence = computed(() =>
  activeEvidenceIndex.value >= 0 ? filteredEvidence.value[activeEvidenceIndex.value] : undefined
);

const hasVisualPages = computed(() => {
  if (documentResp.value) {
    return (
      documentResp.value.side_a.units.some((u) => u.has_visual) ||
      documentResp.value.side_b.units.some((u) => u.has_visual)
    );
  }
  return Boolean(props.pair?.metrics?.visual_summary);
});

const hasTextContent = computed(() => {
  if (documentResp.value) {
    return (
      documentResp.value.side_a.units.some((u) => Boolean(u.text && u.text.trim())) ||
      documentResp.value.side_b.units.some((u) => Boolean(u.text && u.text.trim()))
    );
  }
  return filteredEvidence.value.some((e) => e.channel !== "visual");
});

const totalPagesA = computed(() =>
  Math.max(documentResp.value?.side_a.units.length || 0, props.pair?.input_a_units || 1)
);

const totalPagesB = computed(() =>
  Math.max(documentResp.value?.side_b.units.length || 0, props.pair?.input_b_units || 1)
);

const displayNameA = computed(
  () =>
    documentResp.value?.side_a.display_name ||
    props.pair?.input_a_name ||
    props.summary?.inputs?.[props.pair?.input_a_id || ""]?.display_name ||
    props.pair?.input_a_id ||
    "A 侧"
);

const displayNameB = computed(
  () =>
    documentResp.value?.side_b.display_name ||
    props.pair?.input_b_name ||
    props.summary?.inputs?.[props.pair?.input_b_id || ""]?.display_name ||
    props.pair?.input_b_id ||
    "B 侧"
);

const hasTableData = computed(() => Boolean(tablesResp.value && tablesResp.value.has_tables));

const lensOptions = computed<SegmentOption[]>(() => {
  const opts: SegmentOption[] = [{ value: "text_diff", label: "全文双栏", icon: "split" }];
  if (hasTableData.value) {
    const tblChanges =
      (tablesResp.value?.summary.changed_cells || 0) +
      (tablesResp.value?.summary.added_rows || 0) +
      (tablesResp.value?.summary.deleted_rows || 0);
    opts.push({
      value: "table_diff",
      label: "表格对比",
      icon: "grid",
      badge: tblChanges || "",
    });
  }
  opts.push({ value: "visual", label: "视觉暗房", icon: "image", disabled: !hasVisualPages.value });
  opts.push({
    value: "evidence",
    label: "证据审计",
    icon: "list",
    badge: filteredEvidence.value.length || "",
  });
  return opts;
});

const sourcePages = computed(() => {
  const pages = { A: new Set<number>(), B: new Set<number>() };
  const anchors = activeEvidence.value?.anchors ?? [];
  for (let i = 0; i < anchors.length; i += 1) {
    const a = anchors[i];
    if (a.unit_index && a.side !== "SINGLE") pages[a.side].add(a.unit_index);
  }
  return pages;
});

function cellRange(start: string, span: string, unit: string): string {
  const end = Number(start) + Number(span) - 1;
  return Number(span) > 1 ? `第 ${start}–${end} ${unit}` : `第 ${start} ${unit}`;
}

const tableLocations = computed(() => {
  const locations = new Set<string>();
  const anchors = activeEvidence.value?.anchors ?? [];
  for (let i = 0; i < anchors.length; i += 1) {
    const { side, unit_index, logical_path } = anchors[i];
    if (side === "SINGLE" || unit_index !== (side === "A" ? pageA.value : pageB.value)) continue;
    const cell = logical_path?.match(
      /^mineru\/table_body\/[\d.]+\/cell\/(\d+)\/(\d+)\/(\d+)\/(\d+)(?:\/logical\/(\d+)\/(\d+)\/(\d+))?$/
    );
    if (!cell) continue;
    const [, row, col, rows, cols, logicalRow, logicalCol, logicalCols] = cell;
    const position = cellRange(row, rows, "行") + cellRange(col, cols, "列");
    const logical = logicalRow
      ? `（整表${cellRange(logicalRow, rows, "行")}${cellRange(logicalCol, logicalCols, "列")}）`
      : "";
    locations.add(`${side} 侧 · 第 ${unit_index} 页 · ${position}${logical}`);
  }
  return Array.from(locations);
});

async function loadPairData() {
  const pairId = props.pair?.pair_id;
  if (!pairId) return;
  loading.value = true;
  loadingDoc.value = true;
  loadingTables.value = true;
  tableAlignMode.value = "auto";
  tableKeyCol.value = null;
  errorMsg.value = null;
  try {
    const [evRes, docRes, tblRes] = await Promise.all([
      api.getPairEvidence(props.projectId, props.resultId, pairId),
      api.getPairDocument(props.projectId, props.resultId, pairId).catch(() => null),
      api.getPairTables(props.projectId, props.resultId, pairId).catch(() => null),
    ]);
    if (pairId !== props.pair?.pair_id) return;
    evidenceResp.value = evRes;
    documentResp.value = docRes;
    tablesResp.value = tblRes;

    // Pick smartest initial lens: tables -> table_diff, pure visual -> visual, otherwise full-text diff
    const visualAvailable = Boolean(
      docRes &&
        (docRes.side_a.units.some((u) => u.has_visual) ||
          docRes.side_b.units.some((u) => u.has_visual))
    );
    const textAvailable = Boolean(
      docRes &&
        (docRes.side_a.units.some((u) => Boolean(u.text && u.text.trim())) ||
          docRes.side_b.units.some((u) => Boolean(u.text && u.text.trim())))
    );
    if (tblRes && tblRes.has_tables) {
      activeLens.value = "table_diff";
    } else if (visualAvailable && !textAvailable) {
      activeLens.value = "visual";
    } else if (textAvailable) {
      activeLens.value = "text_diff";
    } else {
      activeLens.value = "evidence";
    }
  } catch (err) {
    if (pairId === props.pair?.pair_id) {
      errorMsg.value = err instanceof Error ? err.message : String(err);
    }
  } finally {
    if (pairId === props.pair?.pair_id) {
      loading.value = false;
      loadingDoc.value = false;
      loadingTables.value = false;
    }
  }
}

async function reloadTables(payload: { alignMode: "auto" | "sequence" | "key"; keyCol: number | null }) {
  if (!props.pair) return;
  tableAlignMode.value = payload.alignMode;
  tableKeyCol.value = payload.keyCol;
  loadingTables.value = true;
  try {
    tablesResp.value = await api.getPairTables(
      props.projectId,
      props.resultId,
      props.pair.pair_id,
      payload
    );
  } catch (err) {
    errorMsg.value = err instanceof Error ? err.message : String(err);
  } finally {
    loadingTables.value = false;
  }
}

function selectEvidence(ev: EvidenceItem) {
  activeEvidenceId.value = ev.evidence_id;
  const ancA = ev.anchors.find((a) => a.side === "A" && a.unit_index);
  const ancB = ev.anchors.find((a) => a.side === "B" && a.unit_index);
  if (ancA && ancA.unit_index) pageA.value = ancA.unit_index;
  if (ancB && ancB.unit_index) pageB.value = ancB.unit_index;
}

function selectEvidenceById(eid: string) {
  const hit = filteredEvidence.value.find((e) => e.evidence_id === eid);
  if (hit) selectEvidence(hit);
}

function stepEvidence(delta: number) {
  if (activeLens.value === "text_diff" && fullTextRef.value && !filteredEvidence.value.length) {
    fullTextRef.value.jumpToChange(delta);
    return;
  }
  const list = filteredEvidence.value;
  if (!list.length) return;
  const cur = activeEvidenceIndex.value >= 0 ? activeEvidenceIndex.value : 0;
  const next = (cur + delta + list.length) % list.length;
  selectEvidence(list[next]);
}

function badgeMeta(ev: EvidenceItem): { cls: string; label: string } {
  switch (ev.type) {
    case "DIFF_DEL":
      return { cls: "del", label: "删除" };
    case "DIFF_ADD":
      return { cls: "add", label: "新增" };
    case "DIFF_MOVE":
      return { cls: "mod", label: "移动" };
    case "DIFF_MOD":
      return { cls: "mod", label: "修改" };
    case "FIELD_DIFF":
      return { cls: "del", label: `字段 · ${ev.field || "关键项"}` };
    case "VISUAL_DIFF":
      return { cls: "gap", label: "视觉差异" };
    case "MATCH_EXACT":
      return { cls: "accent", label: "原文/像素一致" };
    case "MATCH_FUZZY":
      return { cls: "mod", label: "高度相似" };
    default:
      return { cls: "neutral", label: ev.type };
  }
}

function channelLabel(ch: string): string {
  switch (ch) {
    case "text":
      return "正文";
    case "critical_fields":
      return "关键字段";
    case "visual":
      return "视觉";
    case "header_footer":
      return "页眉页脚";
    case "table":
      return "表格单元格";
    default:
      return ch;
  }
}

function reviewLabel(status: ReviewStatus): { cls: string; label: string } {
  switch (status) {
    case "CONFIRMED":
      return { cls: "add", label: "已确认" };
    case "IGNORED":
      return { cls: "neutral", label: "已忽略" };
    default:
      return { cls: "mod", label: "待复核" };
  }
}

async function submitReview(ev: EvidenceItem, status: ReviewStatus) {
  errorMsg.value = null;
  try {
    const comment = commentDrafts.value[ev.evidence_id] || "";
    await api.reviewEvidence(
      props.projectId,
      props.resultId,
      ev.evidence_id,
      ev.review_version,
      status,
      comment
    );
    const refreshed = await api.getPairEvidence(props.projectId, props.resultId, props.pair!.pair_id);
    evidenceResp.value = refreshed;
  } catch (err) {
    if (err instanceof ApiClientError && err.status === 412) {
      errorMsg.value =
        "并发审阅冲突（HTTP 412）：该条证据已被更新，已自动刷新最新版本，请核对后重新提交。";
      const refreshed = await api.getPairEvidence(props.projectId, props.resultId, props.pair!.pair_id);
      evidenceResp.value = refreshed;
      return;
    }
    errorMsg.value = err instanceof Error ? err.message : String(err);
  }
}

function onKeyDown(e: KeyboardEvent) {
  const tag = (e.target as HTMLElement | null)?.tagName;
  if (tag === "INPUT" || tag === "TEXTAREA" || tag === "SELECT") return;
  if (e.key === "j" || (e.altKey && e.key === "ArrowDown")) {
    e.preventDefault();
    stepEvidence(1);
  } else if (e.key === "k" || (e.altKey && e.key === "ArrowUp")) {
    e.preventDefault();
    stepEvidence(-1);
  }
}

watch(filteredEvidence, (items) => {
  if (items.some((item) => item.evidence_id === activeEvidenceId.value)) return;
  if (items.length) selectEvidence(items[0]);
  else activeEvidenceId.value = null;
});

watch(
  () => props.pair?.pair_id,
  () => {
    evidenceResp.value = null;
    documentResp.value = null;
    tablesResp.value = null;
    activeEvidenceId.value = null;
    pageA.value = 1;
    pageB.value = 1;
    void loadPairData();
  },
  { immediate: true }
);

onMounted(() => {
  window.addEventListener("keydown", onKeyDown);
});

onBeforeUnmount(() => {
  window.removeEventListener("keydown", onKeyDown);
});
</script>

<template>
  <section v-if="!pair" class="surface empty-state">
    <div class="empty-icon-wrap">
      <SfIcon name="split" :size="24" />
    </div>
    <h2 class="empty-title">请先选择文档或图像对</h2>
    <p class="empty-desc">返回结果概览矩阵，点击任意文档对即可进入全文双栏与视觉暗房审阅。</p>
    <button type="button" class="btn primary" @click="emit('back-overview')">返回结果概览</button>
  </section>

  <div v-else class="reviewer-stack">
    <!-- Unified macOS Pro Reviewer Toolbar -->
    <section class="surface-compact pro-toolbar">
      <div class="row-nowrap" style="min-width: 0">
        <button type="button" class="btn sm ghost" @click="emit('back-overview')">
          <SfIcon name="arrow-left" :size="14" />
          <span>概览</span>
        </button>

        <div class="pair-badge-title">
          <span class="file-chip" :title="displayNameA">{{ displayNameA }}</span>
          <span class="muted">↔</span>
          <span class="file-chip accent" :title="displayNameB">{{ displayNameB }}</span>
        </div>
      </div>

      <SegmentedControl
        :model-value="activeLens"
        :options="lensOptions"
        size="sm"
        aria-label="审阅视角"
        @update:model-value="(v) => (activeLens = v as ReviewerLens)"
      />

      <div class="row" style="gap: 8px">
        <div v-if="filteredEvidence.length" class="ev-stepper">
          <button
            type="button"
            class="btn sm icon-only ghost"
            title="上一条差异 (K)"
            @click="stepEvidence(-1)"
          >
            <SfIcon name="chevron-up" :size="13" />
          </button>
          <span class="tabular muted" style="font-size: 12px; padding: 0 5px">
            证据 {{ activeEvidenceIndex + 1 }} / {{ filteredEvidence.length }}
          </span>
          <button
            type="button"
            class="btn sm icon-only ghost"
            title="下一条差异 (J)"
            @click="stepEvidence(1)"
          >
            <SfIcon name="chevron-down" :size="13" />
          </button>
        </div>

        <button type="button" class="btn sm" @click="exportModalOpen = true">
          <SfIcon name="download" :size="13" />
          <span>导出报告</span>
        </button>
      </div>
    </section>

    <div v-if="errorMsg" class="banner error" role="alert">
      <SfIcon name="alert" :size="16" />
      <span>{{ errorMsg }}</span>
    </div>
    <div v-else-if="exportNote" class="banner info">
      <SfIcon name="check-circle" :size="16" />
      <span>{{ exportNote }}</span>
    </div>

    <!-- Contextual Cross-Page / Table-Cell Location Bar -->
    <div
      v-if="sourcePages.A.size > 1 || sourcePages.B.size > 1 || tableLocations.length"
      class="surface-compact row"
      style="font-size: 12.5px"
    >
      <template v-if="sourcePages.A.size > 1 || sourcePages.B.size > 1">
        <strong>跨页证据原页</strong>
        <label v-if="sourcePages.A.size" class="row-nowrap" for="reviewer-page-a">
          <span class="muted">A 侧</span>
          <select id="reviewer-page-a" name="page_a" v-model="pageA" class="select" style="min-height: 28px; font-size: 12px">
            <option v-for="n in sourcePages.A" :key="n" :value="n">第 {{ n }} 页</option>
          </select>
        </label>
        <label v-if="sourcePages.B.size" class="row-nowrap" for="reviewer-page-b">
          <span class="muted">B 侧</span>
          <select id="reviewer-page-b" name="page_b" v-model="pageB" class="select" style="min-height: 28px; font-size: 12px">
            <option v-for="n in sourcePages.B" :key="n" :value="n">第 {{ n }} 页</option>
          </select>
        </label>
      </template>

      <template v-if="tableLocations.length">
        <span class="pill accent">表内坐标</span>
        <span v-for="loc in tableLocations" :key="loc" class="tabular">{{ loc }}</span>
      </template>
    </div>

    <!-- ================================================================
         LENS 1: Full-Document Synchronized Side-by-Side Diff
         ================================================================ -->
    <FullTextDiffPane
      v-if="activeLens === 'text_diff'"
      ref="fullTextRef"
      :document-data="documentResp"
      :evidence="filteredEvidence"
      :active-evidence-id="activeEvidenceId"
      :loading="loadingDoc"
      @select-evidence="selectEvidenceById"
      @jump-pages="
        ({ pageA: pa, pageB: pb }) => {
          if (pa) pageA = pa;
          if (pb) pageB = pb;
        }
      "
    />

    <!-- ================================================================
         LENS 2: Beyond Compare Style Table Cell-Level Diff
         ================================================================ -->
    <TableDiffPane
      v-else-if="activeLens === 'table_diff'"
      :tables-data="tablesResp"
      :loading="loadingTables"
      :align-mode="tableAlignMode"
      :selected-key-col="tableKeyCol"
      @reload-tables="reloadTables"
      @select-evidence="selectEvidenceById"
    />

    <!-- ================================================================
         LENS 3: Visual Darkroom Lightbox (Zoom / Pan / Curtain / Blink / Overlay)
         ================================================================ -->
    <VisualCurtainInspector
      v-else-if="activeLens === 'visual'"
      :project-id="projectId"
      :result-id="resultId"
      :pair-id="pair.pair_id"
      :input-a-id="pair.input_a_id"
      :input-b-id="pair.input_b_id"
      :page-a="pageA"
      :page-b="pageB"
      :total-pages-a="totalPagesA"
      :total-pages-b="totalPagesB"
      :evidence="filteredEvidence"
      :active-evidence-id="activeEvidenceId"
      @update:page-a="(p) => (pageA = p)"
      @update:page-b="(p) => (pageB = p)"
    />

    <!-- ================================================================
         Evidence & Audit Review Stream (always shown in Evidence lens, and cleanly below in other lenses)
         ================================================================ -->
    <section class="surface">
      <div class="section-head">
        <div class="row">
          <h2 class="section-title">
            <span>{{ activeLens === "evidence" ? "结构化证据与人工复核" : "差异与匹配证据流" }}</span>
            <span class="pill neutral tabular">{{ filteredEvidence.length }}</span>
          </h2>
          <span class="muted">
            快捷键 <span class="kbd">J</span> / <span class="kbd">K</span> 逐条步进
          </span>
        </div>

        <div class="row">
          <select
            id="reviewer-channel-filter"
            name="channel_filter"
            v-model="channelFilter"
            class="select"
            aria-label="通道筛选"
            style="min-height: 30px; font-size: 12px"
          >
            <option value="all">全部通道</option>
            <option value="table">表格单元格</option>
            <option value="critical_fields">关键字段</option>
            <option value="text">正文原文</option>
            <option value="visual">视觉变化</option>
            <option value="header_footer">独立页眉页脚</option>
          </select>

          <label class="row-nowrap muted" for="reviewer-show-hf" style="font-size: 12px; cursor: pointer">
            <input id="reviewer-show-hf" name="show_header_footer" v-model="showHeaderFooter" type="checkbox" />
            <span>含页眉页脚</span>
          </label>
        </div>
      </div>

      <div v-if="loading" class="row" style="flex-direction: column; align-items: stretch; gap: 10px">
        <div class="skeleton-line" style="width: 45%" />
        <div class="skeleton-line" style="width: 80%" />
      </div>

      <p v-else-if="!filteredEvidence.length" class="muted" style="margin: 8px 0">
        当前筛选条件下无证据条目。
        <template v-if="hasTextContent && activeLens !== 'text_diff'">
          可切换至「全文双栏」查阅完整原文。
        </template>
      </p>

      <div v-else class="ev-list">
        <article
          v-for="ev in filteredEvidence"
          :key="ev.evidence_id"
          class="ev-item"
          :class="{ active: ev.evidence_id === activeEvidenceId }"
          @click="selectEvidence(ev)"
        >
          <div class="ev-head">
            <div class="row" style="gap: 6px">
              <span class="pill" :class="badgeMeta(ev).cls">{{ badgeMeta(ev).label }}</span>
              <span class="pill neutral">{{ channelLabel(ev.channel) }}</span>
              <span v-if="ev.parent_evidence_id" class="pill mod tabular">
                隶属条目 #{{ ev.parent_evidence_id.slice(-6) }}
              </span>
              <span class="secondary-text" style="font-size: 12.5px">{{ ev.explanation }}</span>
            </div>

            <span class="pill tabular" :class="reviewLabel(ev.review_status).cls">
              {{ reviewLabel(ev.review_status).label }} · v{{ ev.review_version }}
            </span>
          </div>

          <!-- Character-level Inline Highlighted Split Diff -->
          <div v-if="ev.old || ev.new" class="split-2 ev-diff-pair">
            <div class="ev-pane old">
              <div class="ev-pane-label">旧值 / A 侧</div>
              <div class="ev-pane-text mono">
                <template v-if="ev.old">
                  <template
                    v-for="(tok, ti) in computeInlineDiff(ev.old, ev.new).oldTokens"
                    :key="ti"
                  >
                    <mark v-if="tok.kind === 'del'" class="tok-del">{{ tok.text }}</mark>
                    <template v-else>{{ tok.text }}</template>
                  </template>
                </template>
                <span v-else class="muted">(无)</span>
              </div>
            </div>

            <div class="ev-pane new">
              <div class="ev-pane-label">新值 / B 侧</div>
              <div class="ev-pane-text mono">
                <template v-if="ev.new">
                  <template
                    v-for="(tok, ti) in computeInlineDiff(ev.old, ev.new).newTokens"
                    :key="ti"
                  >
                    <mark v-if="tok.kind === 'add'" class="tok-add">{{ tok.text }}</mark>
                    <template v-else>{{ tok.text }}</template>
                  </template>
                </template>
                <span v-else class="muted">(无)</span>
              </div>
            </div>
          </div>

          <!-- Optimistic-Lock Audit Controls -->
          <div class="ev-actions" @click.stop>
            <input
              :id="'review-note-' + ev.evidence_id"
              :name="'review_note_' + ev.evidence_id"
              v-model="commentDrafts[ev.evidence_id]"
              class="input"
              style="flex: 1; min-width: 200px; min-height: 30px; font-size: 12.5px"
              placeholder="添加复核说明（仅记录人工意见，不改写机器结论）"
            />
            <button
              v-if="hasVisualPages && activeLens !== 'visual'"
              type="button"
              class="btn sm ghost"
              @click="
                selectEvidence(ev);
                activeLens = 'visual';
              "
            >
              <SfIcon name="eye" :size="13" />
              <span>看原图</span>
            </button>
            <button type="button" class="btn sm primary" @click="submitReview(ev, 'CONFIRMED')">
              <SfIcon name="check" :size="12" />
              <span>确认有效</span>
            </button>
            <button type="button" class="btn sm" @click="submitReview(ev, 'IGNORED')">
              忽略
            </button>
            <button
              v-if="ev.review_status !== 'PENDING'"
              type="button"
              class="btn sm ghost"
              @click="submitReview(ev, 'PENDING')"
            >
              重开
            </button>
          </div>
        </article>
      </div>
    </section>

    <!-- Unified Offline Export Modal -->
    <ExportReportModal
      :open="exportModalOpen"
      :project-id="projectId"
      :result-id="resultId"
      :pairs="pair ? [pair] : []"
      @close="exportModalOpen = false"
      @exported="(note) => (exportNote = note)"
    />
  </div>
</template>

<style scoped>
.reviewer-stack {
  display: flex;
  flex-direction: column;
  gap: 14px;
}

.pro-toolbar {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 12px;
  flex-wrap: wrap;
}

.pair-badge-title {
  display: flex;
  align-items: center;
  gap: 6px;
  min-width: 0;
}

.file-chip {
  font-size: 13px;
  font-weight: 600;
  color: var(--ink-primary);
  max-width: 210px;
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
}

.file-chip.accent {
  color: var(--accent);
}

.ev-stepper {
  display: inline-flex;
  align-items: center;
  padding: 1px;
  border-radius: var(--radius-sm);
  border: 1px solid var(--border-hairline);
  background: var(--bg-well-subtle);
}

.ev-list {
  display: flex;
  flex-direction: column;
  gap: 10px;
}

.ev-item {
  border: 1px solid var(--border-hairline);
  border-radius: var(--radius-md);
  padding: 14px 16px;
  background: var(--bg-surface);
  cursor: pointer;
  display: flex;
  flex-direction: column;
  gap: 10px;
  transition: border-color 140ms ease, box-shadow 140ms ease;
}

.ev-item:hover {
  border-color: var(--border-strong);
}

.ev-item.active {
  border-color: var(--accent);
  box-shadow: 0 0 0 3px var(--accent-soft);
}

.ev-head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 10px;
  flex-wrap: wrap;
}

.ev-diff-pair {
  gap: 10px;
}

.ev-pane {
  border-radius: var(--radius-sm);
  padding: 10px 12px;
  font-size: 12.5px;
}

.ev-pane.old {
  background: var(--diff-del-bg);
  border: 1px solid var(--diff-del-border);
}

.ev-pane.new {
  background: var(--diff-add-bg);
  border: 1px solid var(--diff-add-border);
}

.ev-pane-label {
  font-size: 11px;
  font-weight: 600;
  color: var(--ink-tertiary);
  margin-bottom: 4px;
}

.ev-pane-text {
  white-space: pre-wrap;
  word-break: break-word;
  line-height: 1.6;
  color: var(--ink-primary);
}

.ev-actions {
  display: flex;
  align-items: center;
  gap: 8px;
  flex-wrap: wrap;
}
</style>
