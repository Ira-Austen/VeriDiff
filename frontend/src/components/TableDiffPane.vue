<script setup lang="ts">
import { computed, ref, watch } from "vue";
import type {
  PairTablesResponse,
  TableDiffCell,
  TableDiffRow,
  TableSheetDiff,
} from "../types/api";
import SegmentedControl, { type SegmentOption } from "./ui/SegmentedControl.vue";
import SfIcon from "./ui/SfIcon.vue";

const props = defineProps<{
  tablesData: PairTablesResponse | null;
  loading: boolean;
  alignMode: "auto" | "sequence" | "key";
  selectedKeyCol: number | null;
}>();

const emit = defineEmits<{
  (e: "reload-tables", payload: { alignMode: "auto" | "sequence" | "key"; keyCol: number | null }): void;
  (e: "select-evidence", evidenceId: string): void;
}>();

type DisplayChannel = "dual" | "value" | "formula";

const activeSheetKey = ref<string>("");
const displayChannel = ref<DisplayChannel>("dual");
const diffsOnly = ref(false);
const activeCellRef = ref<{ rowIdx: number; col: number } | null>(null);
const activeDiffIndex = ref(0);
const gridWrap = ref<HTMLDivElement | null>(null);

const channelOptions: SegmentOption[] = [
  { value: "dual", label: "数值 + 公式" },
  { value: "value", label: "仅数值" },
  { value: "formula", label: "仅公式" },
];

const sheets = computed<TableSheetDiff[]>(() => props.tablesData?.sheets ?? []);

const activeSheet = computed<TableSheetDiff | null>(() => {
  if (!sheets.value.length) return null;
  return sheets.value.find((s) => s.sheet_key === activeSheetKey.value) || sheets.value[0];
});

watch(
  sheets,
  (list) => {
    if (!list.length) {
      activeSheetKey.value = "";
      return;
    }
    if (!list.some((s) => s.sheet_key === activeSheetKey.value)) {
      const firstChanged = list.find((s) => s.status !== "equal");
      activeSheetKey.value = (firstChanged || list[0]).sheet_key;
    }
  },
  { immediate: true }
);

const visibleRows = computed<Array<{ origIndex: number; row: TableDiffRow }>>(() => {
  const sheet = activeSheet.value;
  if (!sheet) return [];
  const out: Array<{ origIndex: number; row: TableDiffRow }> = [];
  for (let i = 0; i < sheet.rows.length; i += 1) {
    const r = sheet.rows[i];
    if (diffsOnly.value && r.row_status === "equal" && i > 0) continue;
    out.push({ origIndex: i, row: r });
  }
  return out;
});

const changedCellsList = computed<Array<{ rowIdx: number; col: number; cell: TableDiffCell; row: TableDiffRow }>>(() => {
  const sheet = activeSheet.value;
  if (!sheet) return [];
  const out: Array<{ rowIdx: number; col: number; cell: TableDiffCell; row: TableDiffRow }> = [];
  for (let i = 0; i < sheet.rows.length; i += 1) {
    const r = sheet.rows[i];
    for (let j = 0; j < r.cells.length; j += 1) {
      const cell = r.cells[j];
      if (cell.status !== "equal") {
        out.push({ rowIdx: i, col: cell.col, cell, row: r });
      }
    }
  }
  return out;
});

const inspectedCell = computed(() => {
  const sheet = activeSheet.value;
  if (!sheet || !activeCellRef.value) return null;
  const row = sheet.rows[activeCellRef.value.rowIdx];
  if (!row) return null;
  const cell = row.cells.find((c) => c.col === activeCellRef.value!.col);
  if (!cell) return null;
  return { row, cell };
});

function sheetBadge(sheet: TableSheetDiff): { cls: string; text: string } {
  if (sheet.status === "only_a") return { cls: "del", text: "仅旧版" };
  if (sheet.status === "only_b") return { cls: "add", text: "仅新版" };
  const total =
    sheet.stats.changed_cells + sheet.stats.added_rows + sheet.stats.deleted_rows;
  if (total === 0) return { cls: "add", text: "一致" };
  return { cls: "mod", text: `${total} 处变动` };
}

function selectCell(rowIdx: number, cell: TableDiffCell) {
  activeCellRef.value = { rowIdx, col: cell.col };
  if (cell.evidence_id) emit("select-evidence", cell.evidence_id);
}

function stepChangedCell(delta: number) {
  const list = changedCellsList.value;
  if (!list.length) return;
  activeDiffIndex.value = (activeDiffIndex.value + delta + list.length) % list.length;
  const item = list[activeDiffIndex.value];
  activeCellRef.value = { rowIdx: item.rowIdx, col: item.col };
  if (item.cell.evidence_id) emit("select-evidence", item.cell.evidence_id);
  const el = gridWrap.value?.querySelector(
    `[data-cell="${item.rowIdx}_${item.col}"]`
  ) as HTMLElement | null;
  if (el) el.scrollIntoView({ block: "center", inline: "center", behavior: "smooth" });
}

function onAlignModeChange(mode: "auto" | "sequence" | "key") {
  const col =
    mode === "key"
      ? props.selectedKeyCol || activeSheet.value?.key_col || 1
      : null;
  emit("reload-tables", { alignMode: mode, keyCol: col });
}

function onKeyColChange(col: number) {
  emit("reload-tables", { alignMode: "key", keyCol: col });
}

function formatCellValue(val: string | null | undefined, formula: string | null | undefined): string {
  if (displayChannel.value === "formula") {
    if (formula) return formula;
    return val || "";
  }
  return val || "";
}
</script>

<template>
  <section class="table-shell">
    <!-- Sheet Tabs Strip -->
    <div v-if="sheets.length" class="sheet-tabs" role="tablist" aria-label="工作表切换">
      <button
        v-for="s in sheets"
        :key="s.sheet_key"
        type="button"
        role="tab"
        class="sheet-tab"
        :class="{ active: activeSheet && activeSheet.sheet_key === s.sheet_key }"
        :aria-selected="Boolean(activeSheet && activeSheet.sheet_key === s.sheet_key)"
        @click="
          activeSheetKey = s.sheet_key;
          activeCellRef = null;
          activeDiffIndex = 0;
        "
      >
        <span>{{ s.title }}</span>
        <span
          v-if="(s.sheet_state_a && s.sheet_state_a !== 'visible') || (s.sheet_state_b && s.sheet_state_b !== 'visible')"
          class="pill gap"
          style="font-size: 10px; padding: 1px 5px"
        >
          隐藏表
        </span>
        <span class="pill tabular" :class="sheetBadge(s).cls" style="font-size: 10.5px; padding: 1px 6px">
          {{ sheetBadge(s).text }}
        </span>
      </button>
    </div>

    <!-- Pro Table Toolbar -->
    <div class="table-toolbar">
      <div class="row" style="gap: 8px">
        <label class="row-nowrap muted" for="table-align-mode" style="font-size: 12px">
          <span>行对齐</span>
          <select
            id="table-align-mode"
            name="table_align_mode"
            class="select"
            style="min-height: 29px; font-size: 12px; padding: 3px 8px"
            :value="alignMode"
            @change="onAlignModeChange(($event.target as HTMLSelectElement).value as 'auto' | 'sequence' | 'key')"
          >
            <option value="auto">智能主键对齐</option>
            <option value="sequence">按行序对齐</option>
            <option value="key">指定主键列</option>
          </select>
        </label>

        <label
          v-if="alignMode === 'key' && activeSheet && activeSheet.col_headers.length"
          class="row-nowrap muted"
          for="table-key-col"
          style="font-size: 12px"
        >
          <span>主键列</span>
          <select
            id="table-key-col"
            name="table_key_col"
            class="select"
            style="min-height: 29px; font-size: 12px; padding: 3px 8px"
            :value="selectedKeyCol || activeSheet.key_col || 1"
            @change="onKeyColChange(Number(($event.target as HTMLSelectElement).value))"
          >
            <option
              v-for="(hdr, idx) in activeSheet.col_headers"
              :key="idx"
              :value="idx + 1"
            >
              {{ activeSheet.col_letters[idx] }} · {{ hdr }}
            </option>
          </select>
        </label>

        <span
          v-else-if="activeSheet && activeSheet.key_col"
          class="pill accent"
          style="font-size: 11px"
        >
          已按 {{ activeSheet.col_letters[activeSheet.key_col - 1] }} 列（{{
            activeSheet.col_headers[activeSheet.key_col - 1]
          }}）对齐
        </span>
      </div>

      <div class="row" style="gap: 8px">
        <SegmentedControl
          :model-value="displayChannel"
          :options="channelOptions"
          size="sm"
          aria-label="表格显示通道"
          @update:model-value="(v) => (displayChannel = v as DisplayChannel)"
        />

        <button
          type="button"
          class="btn sm"
          :aria-pressed="diffsOnly"
          @click="diffsOnly = !diffsOnly"
        >
          {{ diffsOnly ? "显示全部行" : "仅看差异行" }}
        </button>

        <div v-if="changedCellsList.length" class="cell-stepper">
          <button
            type="button"
            class="btn sm icon-only ghost"
            title="上一处单元格差异"
            @click="stepChangedCell(-1)"
          >
            <SfIcon name="chevron-up" :size="13" />
          </button>
          <span class="tabular muted" style="font-size: 12px; padding: 0 5px">
            单元格 {{ activeDiffIndex + 1 }} / {{ changedCellsList.length }}
          </span>
          <button
            type="button"
            class="btn sm icon-only ghost"
            title="下一处单元格差异"
            @click="stepChangedCell(1)"
          >
            <SfIcon name="chevron-down" :size="13" />
          </button>
        </div>
      </div>
    </div>

    <!-- Loading / Empty -->
    <div v-if="loading" class="table-loading">
      <div class="skeleton-line" style="width: 60%" />
      <div class="skeleton-line" style="width: 85%" />
      <div class="skeleton-line" style="width: 50%" />
    </div>

    <div v-else-if="!activeSheet || !visibleRows.length" class="empty-state" style="padding: 40px 20px">
      <div class="empty-icon-wrap">
        <SfIcon name="grid" :size="22" />
      </div>
      <div class="empty-title">当前工作表无可展示单元格差异</div>
      <p class="empty-desc">
        {{ diffsOnly ? "全部单元格均一致，可点击「显示全部行」浏览完整表格。" : "当前文档不包含结构化电子表格数据。" }}
      </p>
    </div>

    <!-- Spreadsheet Comparison Grid -->
    <div v-else ref="gridWrap" class="grid-scroll">
      <table class="sheet-grid">
        <thead>
          <tr>
            <th class="gutter-col">A 行</th>
            <th class="gutter-col">B 行</th>
            <th class="sign-col" aria-label="行状态" />
            <th
              v-for="(letter, idx) in activeSheet.col_letters"
              :key="letter"
              class="col-head"
              :class="{ keycol: activeSheet.key_col === idx + 1 }"
            >
              <span class="mono">{{ letter }}</span>
              <span v-if="activeSheet.key_col === idx + 1" class="key-tag">主键</span>
            </th>
          </tr>
        </thead>
        <tbody>
          <tr
            v-for="item in visibleRows"
            :key="`${activeSheet.sheet_key}_${item.origIndex}`"
            :class="`row-${item.row.row_status}`"
          >
            <td class="gutter-cell tabular">{{ item.row.row_a ?? "" }}</td>
            <td class="gutter-cell tabular">{{ item.row.row_b ?? "" }}</td>
            <td class="sign-cell">
              <span v-if="item.row.row_status === 'add'" class="sign-add">+</span>
              <span v-else-if="item.row.row_status === 'del'" class="sign-del">−</span>
              <span v-else-if="item.row.row_status === 'mod'" class="sign-mod">~</span>
            </td>
            <td
              v-for="cell in item.row.cells"
              :key="cell.col"
              :data-cell="`${item.origIndex}_${cell.col}`"
              class="data-cell"
              :class="[
                `cell-${cell.status}`,
                {
                  selected:
                    activeCellRef &&
                    activeCellRef.rowIdx === item.origIndex &&
                    activeCellRef.col === cell.col,
                },
              ]"
              @click="selectCell(item.origIndex, cell)"
            >
              <!-- Equal Cell -->
              <template v-if="cell.status === 'equal'">
                <div class="cell-val">
                  {{ formatCellValue(cell.a?.value || cell.b?.value, cell.a?.formula || cell.b?.formula) }}
                </div>
                <div
                  v-if="displayChannel === 'dual' && (cell.a?.formula || cell.b?.formula)"
                  class="cell-fx mono"
                >
                  fx {{ cell.a?.formula || cell.b?.formula }}
                </div>
              </template>

              <!-- Modified Value Cell -->
              <template v-else-if="cell.status === 'mod'">
                <div class="cell-diff-stack">
                  <span class="cell-old">{{ formatCellValue(cell.a?.value, cell.a?.formula) || "(空)" }}</span>
                  <span class="cell-new">{{ formatCellValue(cell.b?.value, cell.b?.formula) || "(空)" }}</span>
                </div>
                <div
                  v-if="displayChannel === 'dual' && (cell.a?.formula || cell.b?.formula)"
                  class="cell-fx changed mono"
                >
                  fx {{ cell.a?.formula || "数值" }} → {{ cell.b?.formula || "数值" }}
                </div>
              </template>

              <!-- Formula-Only Changed Cell (Same Cached Value!) -->
              <template v-else-if="cell.status === 'formula_changed'">
                <div class="cell-val">
                  <span>{{ cell.b?.value || cell.a?.value }}</span>
                  <span class="fx-pill">公式变更</span>
                </div>
                <div class="cell-fx changed mono">
                  {{ cell.a?.formula || "硬编码" }} → {{ cell.b?.formula || "硬编码" }}
                </div>
              </template>

              <!-- Added Cell -->
              <template v-else-if="cell.status === 'add'">
                <div class="cell-new">{{ formatCellValue(cell.b?.value, cell.b?.formula) }}</div>
                <div v-if="displayChannel === 'dual' && cell.b?.formula" class="cell-fx mono">
                  fx {{ cell.b.formula }}
                </div>
              </template>

              <!-- Deleted Cell -->
              <template v-else-if="cell.status === 'del'">
                <div class="cell-old">{{ formatCellValue(cell.a?.value, cell.a?.formula) }}</div>
                <div v-if="displayChannel === 'dual' && cell.a?.formula" class="cell-fx mono">
                  fx {{ cell.a.formula }}
                </div>
              </template>

              <span
                v-if="cell.a?.cache_missing || cell.b?.cache_missing"
                class="pill gap"
                style="font-size: 10px; padding: 0 5px; margin-top: 3px"
              >
                缓存缺失
              </span>
            </td>
          </tr>
        </tbody>
      </table>
    </div>

    <!-- Bottom Precision Cell Inspector Bar -->
    <div v-if="inspectedCell" class="cell-inspector">
      <div class="inspector-coord">
        <span class="pill accent mono">
          {{ activeSheet?.title }}!{{
            inspectedCell.cell.a?.coord ||
            inspectedCell.cell.b?.coord ||
            `${inspectedCell.cell.col_letter}${inspectedCell.row.row_a || inspectedCell.row.row_b}`
          }}
        </span>
        <span class="muted">
          A 行 {{ inspectedCell.row.row_a ?? "—" }} ↔ B 行 {{ inspectedCell.row.row_b ?? "—" }}
        </span>
      </div>

      <div class="inspector-sides">
        <div class="inspector-box">
          <span class="muted">A 侧（旧版）</span>
          <strong class="mono">{{ inspectedCell.cell.a?.value ?? "(空)" }}</strong>
          <span v-if="inspectedCell.cell.a?.formula" class="pill neutral mono">
            {{ inspectedCell.cell.a.formula }}
          </span>
        </div>
        <div class="inspector-box">
          <span class="muted">B 侧（新版）</span>
          <strong class="mono">{{ inspectedCell.cell.b?.value ?? "(空)" }}</strong>
          <span v-if="inspectedCell.cell.b?.formula" class="pill accent mono">
            {{ inspectedCell.cell.b.formula }}
          </span>
        </div>
      </div>
    </div>
  </section>
</template>

<style scoped>
.table-shell {
  background: var(--bg-surface);
  border: 1px solid var(--border-hairline);
  border-radius: var(--radius-lg);
  box-shadow: var(--shadow-sm);
  overflow: hidden;
  display: flex;
  flex-direction: column;
}

.sheet-tabs {
  display: flex;
  align-items: center;
  gap: 6px;
  padding: 10px 14px 0;
  border-bottom: 1px solid var(--border-hairline);
  background: var(--bg-well-subtle);
  overflow-x: auto;
  scrollbar-width: none;
}

.sheet-tabs::-webkit-scrollbar {
  display: none;
}

.sheet-tab {
  appearance: none;
  border: 1px solid transparent;
  border-bottom: none;
  background: transparent;
  color: var(--ink-secondary);
  padding: 7px 12px 9px;
  border-top-left-radius: 9px;
  border-top-right-radius: 9px;
  font-size: 12.5px;
  font-weight: 500;
  cursor: pointer;
  display: inline-flex;
  align-items: center;
  gap: 6px;
  white-space: nowrap;
  position: relative;
  top: 1px;
}

.sheet-tab:hover {
  color: var(--ink-primary);
}

.sheet-tab.active {
  background: var(--bg-surface);
  border-color: var(--border-hairline);
  color: var(--ink-primary);
  font-weight: 600;
}

.table-toolbar {
  padding: 10px 14px;
  border-bottom: 1px solid var(--border-hairline);
  background: var(--bg-surface);
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 10px;
  flex-wrap: wrap;
}

.cell-stepper {
  display: inline-flex;
  align-items: center;
  padding: 1px;
  border-radius: var(--radius-sm);
  border: 1px solid var(--border-hairline);
  background: var(--bg-well-subtle);
}

.table-loading {
  padding: 28px 20px;
  display: flex;
  flex-direction: column;
  gap: 12px;
}

.grid-scroll {
  max-height: 60vh;
  min-height: 320px;
  overflow: auto;
}

.sheet-grid {
  width: 100%;
  border-collapse: separate;
  border-spacing: 0;
  font-size: 12.5px;
}

.sheet-grid thead th {
  position: sticky;
  top: 0;
  z-index: 5;
  background: var(--bg-well-subtle);
  border-bottom: 1px solid var(--border-hairline);
  border-right: 1px solid var(--border-subtle);
  padding: 7px 10px;
  font-size: 11.5px;
  font-weight: 600;
  color: var(--ink-tertiary);
  text-align: left;
  white-space: nowrap;
}

.gutter-col,
.gutter-cell {
  width: 44px;
  min-width: 44px;
  text-align: right;
  color: var(--ink-tertiary);
  background: var(--bg-well-subtle);
  border-right: 1px solid var(--border-subtle);
  border-bottom: 1px solid var(--border-subtle);
  padding: 6px 8px;
  font-size: 11px;
  user-select: none;
}

.sign-col,
.sign-cell {
  width: 22px;
  min-width: 22px;
  text-align: center;
  background: var(--bg-well-subtle);
  border-right: 1px solid var(--border-hairline);
  border-bottom: 1px solid var(--border-subtle);
  padding: 6px 2px;
  font-weight: 700;
}

.sign-add {
  color: var(--diff-add-ink);
}

.sign-del {
  color: var(--diff-del-ink);
}

.sign-mod {
  color: var(--diff-mod-ink);
}

.col-head.keycol {
  color: var(--accent);
}

.key-tag {
  margin-left: 5px;
  padding: 1px 5px;
  border-radius: 4px;
  font-size: 10px;
  background: var(--accent-soft);
  color: var(--accent);
}

.data-cell {
  min-width: 112px;
  max-width: 280px;
  padding: 7px 10px;
  border-right: 1px solid var(--border-subtle);
  border-bottom: 1px solid var(--border-subtle);
  vertical-align: top;
  cursor: pointer;
  word-break: break-word;
  transition: background-color 100ms ease;
}

.data-cell:hover {
  background: var(--bg-surface-hover);
}

.data-cell.selected {
  box-shadow: inset 0 0 0 2px var(--accent);
}

.row-add .data-cell,
.data-cell.cell-add {
  background: var(--diff-add-bg);
}

.row-del .data-cell,
.data-cell.cell-del {
  background: var(--diff-del-bg);
}

.data-cell.cell-mod {
  background: var(--diff-mod-bg);
}

.data-cell.cell-formula_changed {
  background: var(--gap-bg);
}

.cell-val {
  color: var(--ink-primary);
  display: flex;
  align-items: center;
  gap: 6px;
  flex-wrap: wrap;
}

.cell-diff-stack {
  display: flex;
  flex-direction: column;
  gap: 2px;
}

.cell-old {
  color: var(--diff-del-ink);
  text-decoration: line-through;
  font-size: 12px;
}

.cell-new {
  color: var(--diff-add-ink);
  font-weight: 600;
}

.cell-fx {
  margin-top: 3px;
  font-size: 11px;
  color: var(--ink-tertiary);
}

.cell-fx.changed {
  color: var(--diff-mod-ink);
  font-weight: 500;
}

.fx-pill {
  padding: 0 5px;
  border-radius: 4px;
  font-size: 10px;
  font-weight: 600;
  background: var(--diff-mod-strong);
  color: var(--diff-mod-ink);
}

.cell-inspector {
  padding: 10px 16px;
  border-top: 1px solid var(--border-hairline);
  background: var(--bg-well-subtle);
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 14px;
  flex-wrap: wrap;
  font-size: 12.5px;
}

.inspector-coord {
  display: flex;
  align-items: center;
  gap: 8px;
}

.inspector-sides {
  display: flex;
  align-items: center;
  gap: 16px;
  flex-wrap: wrap;
}

.inspector-box {
  display: flex;
  align-items: center;
  gap: 7px;
}
</style>
