<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, ref, watch } from "vue";
import { api } from "../api/client";
import type {
  ExportFormat,
  ExportRecordItem,
  ExportRedactionOptions,
  MatrixPairItem,
} from "../types/api";
import SfIcon from "./ui/SfIcon.vue";

const props = defineProps<{
  open: boolean;
  projectId: string | null;
  resultId: string | null;
  pairs?: MatrixPairItem[];
}>();

const emit = defineEmits<{
  (e: "close"): void;
  (e: "exported", note: string): void;
}>();

const redaction = ref<ExportRedactionOptions>({
  reveal_text: true,
  reveal_images: true,
  reveal_comments: true,
  reveal_metadata: true,
});

const busyFormat = ref<string | null>(null);
const errorMsg = ref<string | null>(null);
const statusNote = ref<string | null>(null);
const historyList = ref<ExportRecordItem[]>([]);
const loadingHistory = ref(false);

const canRedlineDocx = computed(() => {
  if (!props.pairs || props.pairs.length !== 1) return false;
  const p = props.pairs[0];
  return (
    String(p.input_a_format || "").toLowerCase() === "docx" &&
    String(p.input_b_format || "").toLowerCase() === "docx"
  );
});

const redactedCount = computed(() => {
  let n = 0;
  if (!redaction.value.reveal_text) n += 1;
  if (!redaction.value.reveal_images) n += 1;
  if (!redaction.value.reveal_comments) n += 1;
  if (!redaction.value.reveal_metadata) n += 1;
  return n;
});

function formatBytes(n: number): string {
  if (!n || n <= 0) return "—";
  if (n < 1024) return `${n} B`;
  if (n < 1024 * 1024) return `${(n / 1024).toFixed(1)} KB`;
  return `${(n / (1024 * 1024)).toFixed(2)} MB`;
}

function formatLabel(fmt: ExportFormat): string {
  switch (fmt) {
    case "html":
      return "离线 HTML";
    case "docx":
      return "Word 证据报告";
    case "redline_docx":
      return "Word 修订稿";
    case "csv":
      return "CSV 清单";
    case "json":
      return "JSON 快照";
    default:
      return fmt;
  }
}

function shortTime(iso: string): string {
  if (!iso) return "";
  return iso.replace("T", " ").slice(0, 19);
}

async function refreshHistory() {
  if (!props.projectId || !props.resultId) return;
  loadingHistory.value = true;
  try {
    const res = await api.listResultExports(props.projectId, props.resultId);
    historyList.value = res.exports;
  } catch {
    // non-fatal
  } finally {
    loadingHistory.value = false;
  }
}

async function runExport(format: ExportFormat, mode: "download" | "preview" | "print") {
  if (!props.projectId || !props.resultId || busyFormat.value) return;
  errorMsg.value = null;
  statusNote.value = null;
  busyFormat.value = `${format}:${mode}`;
  try {
    const res = await api.createExport(props.projectId, props.resultId, format, {
      ...redaction.value,
    });
    const note = `已冻结生成 ${formatLabel(format)}（审阅截止点 #${res.review_cutoff_seq}${
      res.byte_length ? ` · ${formatBytes(res.byte_length)}` : ""
    }）`;
    statusNote.value = note;
    emit("exported", note);
    void refreshHistory();

    if (mode === "print" && format === "html") {
      window.open(`${res.download_url}?inline=1#print`, "_blank");
    } else if (mode === "preview" && format === "html") {
      window.open(`${res.download_url}?inline=1`, "_blank");
    } else {
      window.open(res.download_url, "_blank");
    }
  } catch (err) {
    errorMsg.value = err instanceof Error ? err.message : String(err);
  } finally {
    busyFormat.value = null;
  }
}

function onKeyDown(e: KeyboardEvent) {
  if (e.key === "Escape" && props.open) {
    emit("close");
  }
}

watch(
  () => props.open,
  (isOpen) => {
    if (isOpen) {
      errorMsg.value = null;
      statusNote.value = null;
      void refreshHistory();
    }
  }
);

onMounted(() => window.addEventListener("keydown", onKeyDown));
onBeforeUnmount(() => window.removeEventListener("keydown", onKeyDown));
</script>

<template>
  <Teleport to="body">
    <div v-if="open" class="export-backdrop" role="dialog" aria-modal="true" aria-labelledby="export-modal-title" @click="emit('close')">
      <div class="export-sheet surface" @click.stop>
        <header class="export-head">
          <div>
            <h2 id="export-modal-title" class="export-title">离线报告导出中心</h2>
            <p class="export-sub">
              导出快照将冻结当前人工审阅状态，完全离线可用，无外部网络依赖。
            </p>
          </div>
          <button type="button" class="btn sm ghost icon-only" aria-label="关闭导出窗口" @click="emit('close')">
            <SfIcon name="x" :size="15" />
          </button>
        </header>

        <div v-if="errorMsg" class="banner error" role="alert">
          <SfIcon name="alert" :size="15" />
          <span>{{ errorMsg }}</span>
        </div>
        <div v-else-if="statusNote" class="banner info">
          <SfIcon name="check-circle" :size="15" />
          <span>{{ statusNote }}</span>
        </div>

        <!-- Disclosure / Redaction Policy Controls -->
        <section class="redaction-box">
          <div class="redaction-head">
            <span class="redaction-title">
              <SfIcon name="shield" :size="14" />
              <span>披露与脱敏策略</span>
            </span>
            <span class="pill" :class="redactedCount > 0 ? 'mod' : 'add'">
              {{ redactedCount > 0 ? `已开启 ${redactedCount} 项脱敏` : "完整披露模式" }}
            </span>
          </div>
          <div class="redaction-grid">
            <label for="exp-reveal-text" class="check-item">
              <input
                id="exp-reveal-text"
                v-model="redaction.reveal_text"
                name="exp_reveal_text"
                type="checkbox"
              />
              <span>包含正文与表格原值/公式</span>
            </label>
            <label for="exp-reveal-images" class="check-item">
              <input
                id="exp-reveal-images"
                v-model="redaction.reveal_images"
                name="exp_reveal_images"
                type="checkbox"
              />
              <span>嵌入视觉原图与红框热区图</span>
            </label>
            <label for="exp-reveal-comments" class="check-item">
              <input
                id="exp-reveal-comments"
                v-model="redaction.reveal_comments"
                name="exp_reveal_comments"
                type="checkbox"
              />
              <span>包含人工复核批注记录</span>
            </label>
            <label for="exp-reveal-metadata" class="check-item">
              <input
                id="exp-reveal-metadata"
                v-model="redaction.reveal_metadata"
                name="exp_reveal_metadata"
                type="checkbox"
              />
              <span>保留文件名与目录路径元数据</span>
            </label>
          </div>
        </section>

        <!-- Primary Interactive / Print Reports -->
        <section class="export-section">
          <div class="section-cap">审阅与归档报告</div>
          <div class="format-grid">
            <div class="format-card featured">
              <div class="format-card-top">
                <div class="format-name">交互式离线审阅报告</div>
                <span class="pill accent">推荐 · .html</span>
              </div>
              <p class="format-desc">
                单文件完全离线，内置视觉红框热区图、卷帘对比滑块、表格公式明细、字符级差异高亮与相似聚簇。
              </p>
              <div class="format-actions">
                <button
                  type="button"
                  class="btn sm primary"
                  :disabled="busyFormat !== null"
                  @click="runExport('html', 'download')"
                >
                  <SfIcon name="download" :size="13" />
                  <span>{{ busyFormat === 'html:download' ? '生成中…' : '下载 HTML' }}</span>
                </button>
                <button
                  type="button"
                  class="btn sm"
                  :disabled="busyFormat !== null"
                  @click="runExport('html', 'preview')"
                >
                  <SfIcon name="eye" :size="13" />
                  <span>在线预览</span>
                </button>
                <button
                  type="button"
                  class="btn sm"
                  :disabled="busyFormat !== null"
                  @click="runExport('html', 'print')"
                >
                  <SfIcon name="file" :size="13" />
                  <span>打印 / 另存 PDF</span>
                </button>
              </div>
            </div>

            <div class="format-card">
              <div class="format-card-top">
                <div class="format-name">Word 归档证据报告</div>
                <span class="pill neutral">.docx</span>
              </div>
              <p class="format-desc">
                正式归档排版，含覆盖缺口、相似聚簇、表格单元格/公式变动表、视觉红框热区附图及复核签批。
              </p>
              <div class="format-actions">
                <button
                  type="button"
                  class="btn sm"
                  :disabled="busyFormat !== null"
                  @click="runExport('docx', 'download')"
                >
                  <SfIcon name="download" :size="13" />
                  <span>{{ busyFormat === 'docx:download' ? '生成中…' : '导出 Word' }}</span>
                </button>
              </div>
            </div>

            <div class="format-card">
              <div class="format-card-top">
                <div class="format-name">Word 修订稿写回</div>
                <span class="pill" :class="canRedlineDocx ? 'add' : 'neutral'">Redline</span>
              </div>
              <p class="format-desc">
                {{
                  canRedlineDocx
                    ? "基于基准 DOCX 生成带原生修订追踪（Track Changes）且经双视图回环验证的红线稿。"
                    : "仅限单对 DOCX ↔ DOCX 纯正文比对结果可用（当前结果不满足前置条件）。"
                }}
              </p>
              <div class="format-actions">
                <button
                  type="button"
                  class="btn sm"
                  :disabled="busyFormat !== null || !canRedlineDocx"
                  @click="runExport('redline_docx', 'download')"
                >
                  <SfIcon name="download" :size="13" />
                  <span>{{ busyFormat === 'redline_docx:download' ? '生成中…' : '写回修订稿' }}</span>
                </button>
              </div>
            </div>

            <div class="format-card">
              <div class="format-card-top">
                <div class="format-name">结构化数据导出</div>
                <span class="pill neutral">.csv / .json</span>
              </div>
              <p class="format-desc">
                CSV 已做 Excel 公式注入安全转义；JSON 保留完整版本快照与锚点坐标，便于二次审计归档。
              </p>
              <div class="format-actions">
                <button
                  type="button"
                  class="btn sm"
                  :disabled="busyFormat !== null"
                  @click="runExport('csv', 'download')"
                >
                  <SfIcon name="download" :size="13" />
                  <span>{{ busyFormat === 'csv:download' ? '生成中…' : '导出 CSV' }}</span>
                </button>
                <button
                  type="button"
                  class="btn sm"
                  :disabled="busyFormat !== null"
                  @click="runExport('json', 'download')"
                >
                  <SfIcon name="download" :size="13" />
                  <span>{{ busyFormat === 'json:download' ? '生成中…' : '导出 JSON' }}</span>
                </button>
              </div>
            </div>
          </div>
        </section>

        <!-- Frozen Export History -->
        <section v-if="historyList.length > 0 || loadingHistory" class="history-box">
          <div class="section-cap">本结果已冻结的历史导出（{{ historyList.length }}）</div>
          <div v-if="loadingHistory && !historyList.length" class="muted" style="font-size: 12px">
            正在加载历史记录…
          </div>
          <ul v-else class="history-list">
            <li v-for="item in historyList.slice(0, 6)" :key="item.export_id" class="history-row">
              <div class="row" style="gap: 8px; flex-wrap: wrap">
                <span class="pill neutral">{{ formatLabel(item.format) }}</span>
                <span class="tabular" style="font-size: 12px; color: var(--ink-secondary)">
                  截止点 #{{ item.review_cutoff_seq }} · {{ formatBytes(item.byte_length) }} ·
                  {{ shortTime(item.created_at) }}
                </span>
              </div>
              <div class="row" style="gap: 6px">
                <a
                  v-if="item.format === 'html'"
                  class="btn sm ghost"
                  :href="`${item.download_url}?inline=1`"
                  target="_blank"
                  rel="noopener"
                >
                  预览
                </a>
                <a class="btn sm ghost" :href="item.download_url" target="_blank" rel="noopener">
                  下载
                </a>
              </div>
            </li>
          </ul>
        </section>
      </div>
    </div>
  </Teleport>
</template>

<style scoped>
.export-backdrop {
  position: fixed;
  top: 0;
  left: 0;
  right: 0;
  bottom: 0;
  background: rgba(0, 0, 0, 0.42);
  display: flex;
  align-items: center;
  justify-content: center;
  padding: 20px;
  z-index: 1200;
}

.export-sheet {
  width: 100%;
  max-width: 720px;
  max-height: 88vh;
  overflow-y: auto;
  display: flex;
  flex-direction: column;
  gap: 14px;
  padding: 20px 22px;
  box-shadow: var(--shadow-lg);
}

.export-head {
  display: flex;
  align-items: flex-start;
  justify-content: space-between;
  gap: 12px;
}

.export-title {
  margin: 0;
  font-size: 17px;
  font-weight: 600;
  letter-spacing: -0.015em;
}

.export-sub {
  margin: 4px 0 0;
  font-size: 12.5px;
  color: var(--ink-secondary);
}

.redaction-box {
  background: var(--bg-well-subtle);
  border: 1px solid var(--border-hairline);
  border-radius: var(--radius-md);
  padding: 12px 14px;
  display: flex;
  flex-direction: column;
  gap: 10px;
}

.redaction-head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
}

.redaction-title {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  font-size: 13px;
  font-weight: 600;
}

.redaction-grid {
  display: grid;
  grid-template-columns: repeat(auto-fit, minmax(220px, 1fr));
  gap: 8px 14px;
}

.check-item {
  display: inline-flex;
  align-items: center;
  gap: 7px;
  font-size: 12.5px;
  color: var(--ink-primary);
  cursor: pointer;
  user-select: none;
}

.section-cap {
  font-size: 12px;
  font-weight: 600;
  color: var(--ink-secondary);
  margin-bottom: 8px;
}

.format-grid {
  display: grid;
  grid-template-columns: repeat(auto-fit, minmax(290px, 1fr));
  gap: 10px;
}

.format-card {
  border: 1px solid var(--border-hairline);
  border-radius: var(--radius-md);
  background: var(--bg-surface);
  padding: 13px 14px;
  display: flex;
  flex-direction: column;
  gap: 8px;
}

.format-card.featured {
  border-color: var(--accent);
  background: var(--bg-well-subtle);
}

.format-card-top {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
}

.format-name {
  font-size: 13.5px;
  font-weight: 600;
}

.format-desc {
  margin: 0;
  font-size: 12px;
  line-height: 1.5;
  color: var(--ink-secondary);
  flex: 1;
}

.format-actions {
  display: flex;
  flex-wrap: wrap;
  gap: 6px;
  margin-top: 2px;
}

.history-box {
  border-top: 1px solid var(--border-hairline);
  padding-top: 12px;
}

.history-list {
  list-style: none;
  margin: 0;
  padding: 0;
  display: flex;
  flex-direction: column;
  gap: 6px;
}

.history-row {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 10px;
  padding: 6px 10px;
  border-radius: var(--radius-sm);
  background: var(--bg-well-subtle);
}

.history-row a.btn {
  text-decoration: none;
}
</style>
