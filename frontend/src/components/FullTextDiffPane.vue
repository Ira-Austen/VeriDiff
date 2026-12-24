<script setup lang="ts">
import { computed, ref, watch } from "vue";
import type { EvidenceItem, PairDocumentResponse } from "../types/api";
import { buildSideBySideRows, type SideBySideRow } from "../utils/diffHighlight";
import SfIcon from "./ui/SfIcon.vue";

const props = defineProps<{
  documentData: PairDocumentResponse | null;
  evidence: EvidenceItem[];
  activeEvidenceId: string | null;
  loading: boolean;
}>();

const emit = defineEmits<{
  (e: "select-evidence", evidenceId: string): void;
  (e: "jump-pages", payload: { pageA?: number; pageB?: number }): void;
}>();

const syncScroll = ref(true);
const changesOnly = ref(false);
const activeChangeIdx = ref(0);

const leftPane = ref<HTMLDivElement | null>(null);
const rightPane = ref<HTMLDivElement | null>(null);
let syncing = false;

const built = computed(() => {
  if (!props.documentData) {
    return { rows: [] as SideBySideRow[], minimap: [], changeRowIndices: [] as number[] };
  }
  return buildSideBySideRows(
    props.documentData.side_a.units,
    props.documentData.side_b.units,
    props.evidence
  );
});

const displayedRows = computed(() => {
  const all = built.value.rows;
  if (!changesOnly.value) return all;
  const keep = new Set<number>();
  const changes = built.value.changeRowIndices;
  for (let i = 0; i < changes.length; i += 1) {
    const idx = changes[i];
    for (let d = -2; d <= 2; d += 1) {
      const k = idx + d;
      if (k >= 0 && k < all.length) keep.add(k);
    }
  }
  return all.filter((r, i) => r.kind === "page_header" || keep.has(i));
});

const changeCount = computed(() => built.value.changeRowIndices.length);

function onPaneScroll(source: "left" | "right") {
  if (!syncScroll.value || syncing) return;
  const src = source === "left" ? leftPane.value : rightPane.value;
  const dst = source === "left" ? rightPane.value : leftPane.value;
  if (!src || !dst) return;
  syncing = true;
  dst.scrollTop = src.scrollTop;
  dst.scrollLeft = src.scrollLeft;
  window.requestAnimationFrame(() => {
    syncing = false;
  });
}

function scrollToRowKey(rowKey: string) {
  const leftEl = leftPane.value?.querySelector(`[data-row="${rowKey}"]`) as HTMLElement | null;
  const rightEl = rightPane.value?.querySelector(`[data-row="${rowKey}"]`) as HTMLElement | null;
  if (leftEl && leftPane.value) {
    const top = Math.max(0, leftEl.offsetTop - 96);
    leftPane.value.scrollTo({ top, behavior: "smooth" });
  }
  if (rightEl && rightPane.value) {
    const top = Math.max(0, rightEl.offsetTop - 96);
    rightPane.value.scrollTo({ top, behavior: "smooth" });
  }
}

function jumpToChange(delta: number) {
  const list = built.value.changeRowIndices;
  if (!list.length) return;
  activeChangeIdx.value = (activeChangeIdx.value + delta + list.length) % list.length;
  const row = built.value.rows[list[activeChangeIdx.value]];
  if (row) {
    scrollToRowKey(row.rowKey);
    if (row.evidenceId) emit("select-evidence", row.evidenceId);
  }
}

function jumpToMinimapRow(rowIndex: number) {
  const row = built.value.rows[rowIndex];
  if (!row) return;
  scrollToRowKey(row.rowKey);
  if (row.evidenceId) emit("select-evidence", row.evidenceId);
}

function onRowClick(row: SideBySideRow) {
  if (row.evidenceId) {
    emit("select-evidence", row.evidenceId);
  }
  if (row.leftUnitIndex || row.rightUnitIndex) {
    emit("jump-pages", {
      pageA: row.leftUnitIndex || undefined,
      pageB: row.rightUnitIndex || undefined,
    });
  }
}

watch(
  () => props.activeEvidenceId,
  (eid) => {
    if (!eid) return;
    const hit = built.value.rows.find((r) => r.evidenceId === eid);
    if (hit) scrollToRowKey(hit.rowKey);
  }
);

defineExpose({ jumpToChange });
</script>

<template>
  <section class="diff-shell">
    <!-- Toolbar -->
    <div class="diff-toolbar">
      <div class="row">
        <span class="toolbar-label">
          <SfIcon name="split" :size="14" />
          <span>全文同步双栏对照</span>
        </span>
        <span class="pill neutral tabular">{{ changeCount }} 处行级变更</span>
      </div>

      <div class="row">
        <button
          type="button"
          class="btn sm"
          :aria-pressed="changesOnly"
          @click="changesOnly = !changesOnly"
        >
          {{ changesOnly ? "显示全文" : "仅看差异上下文" }}
        </button>
        <button
          type="button"
          class="btn sm"
          :aria-pressed="syncScroll"
          @click="syncScroll = !syncScroll"
        >
          <SfIcon name="link" :size="12" />
          <span>{{ syncScroll ? "同步滚动已锁" : "独立滚动" }}</span>
        </button>

        <div class="stepper" v-if="changeCount > 0">
          <button
            type="button"
            class="btn sm icon-only ghost"
            title="上一处差异 (K)"
            @click="jumpToChange(-1)"
          >
            <SfIcon name="chevron-up" :size="13" />
          </button>
          <span class="tabular muted" style="padding: 0 6px; font-size: 12px">
            {{ activeChangeIdx + 1 }} / {{ changeCount }}
          </span>
          <button
            type="button"
            class="btn sm icon-only ghost"
            title="下一处差异 (J)"
            @click="jumpToChange(1)"
          >
            <SfIcon name="chevron-down" :size="13" />
          </button>
        </div>
      </div>
    </div>

    <div v-if="loading" class="diff-loading">
      <div class="skeleton-line" style="width: 64%" />
      <div class="skeleton-line" style="width: 82%" />
      <div class="skeleton-line" style="width: 55%" />
    </div>

    <div v-else-if="!displayedRows.length" class="empty-state" style="padding: 40px 20px">
      <div class="empty-icon-wrap">
        <SfIcon name="file" :size="22" />
      </div>
      <div class="empty-title">当前比对未包含正文文本</div>
      <p class="empty-desc">
        若本次为纯视觉/图像比对，请切换到上方「视觉审阅」视角进行缩放、卷帘与闪烁找茬。
      </p>
    </div>

    <div v-else class="diff-body">
      <!-- Left Side Header + Pane -->
      <div class="pane-col">
        <div class="pane-head">
          <span class="pill neutral">A · 旧版</span>
          <span class="pane-filename">
            {{ documentData?.side_a.display_name || "A 侧" }}
          </span>
        </div>
        <div ref="leftPane" class="pane-scroll" @scroll="onPaneScroll('left')">
          <div
            v-for="row in displayedRows"
            :key="'L_' + row.rowKey"
            :data-row="row.rowKey"
            class="code-row"
            :class="[
              row.kind === 'del' || row.kind === 'mod' ? 'is-del' : '',
              row.kind === 'add' ? 'is-ghost' : '',
              row.kind === 'page_header' ? 'is-header' : '',
              row.evidenceId && row.evidenceId === activeEvidenceId ? 'is-selected' : '',
            ]"
            @click="onRowClick(row)"
          >
            <template v-if="row.kind === 'page_header'">
              <div class="page-divider">{{ row.label }}</div>
            </template>
            <template v-else>
              <span class="gutter tabular">{{ row.leftLineNo ?? "" }}</span>
              <span class="sign">{{ row.kind === "del" ? "−" : row.kind === "mod" ? "~" : "" }}</span>
              <span class="line-text">
                <template v-for="(tok, ti) in row.leftTokens" :key="ti">
                  <mark v-if="tok.kind === 'del'" class="tok-del">{{ tok.text }}</mark>
                  <template v-else>{{ tok.text }}</template>
                </template>
              </span>
            </template>
          </div>
        </div>
      </div>

      <!-- Right Side Header + Pane -->
      <div class="pane-col">
        <div class="pane-head">
          <span class="pill accent">B · 新版</span>
          <span class="pane-filename">
            {{ documentData?.side_b.display_name || "B 侧" }}
          </span>
        </div>
        <div ref="rightPane" class="pane-scroll" @scroll="onPaneScroll('right')">
          <div
            v-for="row in displayedRows"
            :key="'R_' + row.rowKey"
            :data-row="row.rowKey"
            class="code-row"
            :class="[
              row.kind === 'add' || row.kind === 'mod' ? 'is-add' : '',
              row.kind === 'del' ? 'is-ghost' : '',
              row.kind === 'page_header' ? 'is-header' : '',
              row.evidenceId && row.evidenceId === activeEvidenceId ? 'is-selected' : '',
            ]"
            @click="onRowClick(row)"
          >
            <template v-if="row.kind === 'page_header'">
              <div class="page-divider">{{ row.label }}</div>
            </template>
            <template v-else>
              <span class="gutter tabular">{{ row.rightLineNo ?? "" }}</span>
              <span class="sign">{{ row.kind === "add" ? "+" : row.kind === "mod" ? "~" : "" }}</span>
              <span class="line-text">
                <template v-for="(tok, ti) in row.rightTokens" :key="ti">
                  <mark v-if="tok.kind === 'add'" class="tok-add">{{ tok.text }}</mark>
                  <template v-else>{{ tok.text }}</template>
                </template>
              </span>
            </template>
          </div>
        </div>
      </div>

      <!-- Diff Minimap Track -->
      <div class="minimap-track" aria-label="全文差异位置导航条">
        <button
          v-for="(band, bi) in built.minimap"
          :key="bi"
          type="button"
          class="minimap-mark"
          :class="band.kind"
          :style="{ top: `${(band.ratio * 100).toFixed(2)}%` }"
          :title="`跳转到第 ${band.rowIndex + 1} 行变更`"
          @click="jumpToMinimapRow(band.rowIndex)"
        />
      </div>
    </div>
  </section>
</template>

<style scoped>
.diff-shell {
  background: var(--bg-surface);
  border: 1px solid var(--border-hairline);
  border-radius: var(--radius-lg);
  box-shadow: var(--shadow-sm);
  overflow: hidden;
  display: flex;
  flex-direction: column;
}

.diff-toolbar {
  padding: 10px 16px;
  border-bottom: 1px solid var(--border-hairline);
  background: var(--bg-well-subtle);
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 12px;
  flex-wrap: wrap;
}

.toolbar-label {
  display: inline-flex;
  align-items: center;
  gap: 7px;
  font-size: 13.5px;
  font-weight: 600;
  color: var(--ink-primary);
}

.stepper {
  display: inline-flex;
  align-items: center;
  padding: 2px;
  border-radius: var(--radius-sm);
  border: 1px solid var(--border-hairline);
  background: var(--bg-surface);
}

.diff-loading {
  padding: 28px 22px;
  display: flex;
  flex-direction: column;
  gap: 12px;
}

.diff-body {
  display: grid;
  grid-template-columns: minmax(0, 1fr) minmax(0, 1fr) 16px;
  height: 62vh;
  min-height: 380px;
}

.pane-col {
  display: flex;
  flex-direction: column;
  min-width: 0;
  min-height: 0;
  border-right: 1px solid var(--border-hairline);
}

.pane-head {
  padding: 8px 12px;
  border-bottom: 1px solid var(--border-subtle);
  background: var(--bg-surface);
  display: flex;
  align-items: center;
  gap: 8px;
  min-width: 0;
}

.pane-filename {
  font-size: 12.5px;
  font-weight: 600;
  color: var(--ink-primary);
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
}

.pane-scroll {
  flex: 1;
  min-height: 0;
  overflow: auto;
  font-family: var(--font-mono);
  font-size: 12.5px;
  line-height: 1.65;
}

.code-row {
  display: flex;
  align-items: stretch;
  min-height: 22px;
  cursor: pointer;
  border-bottom: 1px solid transparent;
}

.code-row:hover:not(.is-header) {
  background: var(--bg-surface-hover);
}

.code-row.is-del {
  background: var(--diff-del-bg);
}

.code-row.is-add {
  background: var(--diff-add-bg);
}

.code-row.is-ghost {
  background: var(--bg-well-subtle);
  opacity: 0.52;
}

.code-row.is-selected {
  box-shadow: inset 0 0 0 1px var(--accent);
}

.code-row.is-header {
  background: var(--bg-well-subtle);
  border-top: 1px solid var(--border-subtle);
  border-bottom: 1px solid var(--border-subtle);
  cursor: default;
}

.page-divider {
  padding: 4px 12px;
  font-family: var(--font-ui);
  font-size: 11.5px;
  font-weight: 600;
  color: var(--ink-tertiary);
}

.gutter {
  width: 44px;
  flex-shrink: 0;
  text-align: right;
  padding: 1px 8px 1px 4px;
  color: var(--ink-tertiary);
  user-select: none;
  border-right: 1px solid var(--border-subtle);
  font-size: 11.5px;
}

.sign {
  width: 18px;
  flex-shrink: 0;
  text-align: center;
  font-weight: 700;
  color: var(--ink-tertiary);
  user-select: none;
}

.code-row.is-del .sign {
  color: var(--diff-del-ink);
}

.code-row.is-add .sign {
  color: var(--diff-add-ink);
}

.line-text {
  flex: 1;
  min-width: 0;
  padding: 1px 10px 1px 4px;
  white-space: pre-wrap;
  word-break: break-word;
  color: var(--ink-primary);
}

.minimap-track {
  position: relative;
  background: var(--bg-well-subtle);
  height: 100%;
}

.minimap-mark {
  position: absolute;
  left: 2px;
  right: 2px;
  height: 4px;
  min-height: 3px;
  border: none;
  border-radius: 2px;
  padding: 0;
  cursor: pointer;
}

.minimap-mark.del {
  background: var(--diff-del-ink);
}

.minimap-mark.add {
  background: var(--diff-add-ink);
}

.minimap-mark.mod {
  background: var(--diff-mod-ink);
}

@media (max-width: 900px) {
  .diff-body {
    grid-template-columns: minmax(0, 1fr);
    height: auto;
  }
  .pane-scroll {
    max-height: 340px;
  }
  .minimap-track {
    display: none;
  }
}
</style>
