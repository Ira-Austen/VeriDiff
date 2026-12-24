<script setup lang="ts">
import { computed, ref } from "vue";
import { api } from "../api/client";
import type {
  FolderCompareRules,
  PairingEntry,
  PairingResponse,
  SyncDirection,
  SyncManifestFormat,
} from "../types/api";
import {
  buildFolderPairingTree,
  type FolderLeafItem,
  type FolderNodeStatus,
  type FolderTreeNode,
} from "../utils/folderTree";
import SegmentedControl, { type SegmentOption } from "./ui/SegmentedControl.vue";
import SfIcon from "./ui/SfIcon.vue";

const props = defineProps<{
  projectId: string | null;
}>();

const emit = defineEmits<{
  (e: "pairing-confirmed", version: number): void;
  (e: "back-to-compare"): void;
}>();

const proposal = ref<PairingResponse | null>(null);
const selectedPending = ref<Record<string, boolean>>({});
const statusFilter = ref<"all" | FolderNodeStatus>("all");
const hideIdentical = ref(false);
const collapsedDirs = ref<Record<string, boolean>>({});
const rulesPanelOpen = ref(true);
const loading = ref(false);
const exportingSync = ref(false);
const errorMsg = ref<string | null>(null);
const syncNote = ref<string | null>(null);
const confirmedVersion = ref<number | null>(null);

// Advanced Folder Comparison Rules form state
const includeGlobsText = ref("");
const excludeGlobsText = ref("");
const minKbText = ref("");
const maxKbText = ref("");
const ignoreHiddenFiles = ref(false);
const caseInsensitivePaths = ref(false);
const detectCrossDirMoves = ref(true);
const detectSimilarRenames = ref(true);
const autoConfirmExactMoves = ref(false);

const syncDirection = ref<SyncDirection>("mirror_old_to_new");

function splitCsvPatterns(raw: string): string[] {
  return raw
    .split(/[,，\n]/)
    .map((s) => s.trim())
    .filter((s) => s.length > 0);
}

function buildRulesPayload(): FolderCompareRules {
  const minKb = minKbText.value.trim() ? Number(minKbText.value.trim()) : null;
  const maxKb = maxKbText.value.trim() ? Number(maxKbText.value.trim()) : null;
  return {
    include_globs: splitCsvPatterns(includeGlobsText.value),
    exclude_globs: splitCsvPatterns(excludeGlobsText.value),
    include_extensions: [],
    exclude_extensions: [],
    min_bytes: minKb !== null && !Number.isNaN(minKb) && minKb >= 0 ? Math.round(minKb * 1024) : null,
    max_bytes: maxKb !== null && !Number.isNaN(maxKb) && maxKb >= 0 ? Math.round(maxKb * 1024) : null,
    ignore_hidden_files: ignoreHiddenFiles.value,
    case_insensitive_paths: caseInsensitivePaths.value,
    detect_cross_dir_moves: detectCrossDirMoves.value,
    detect_similar_renames: detectSimilarRenames.value,
    rename_similarity_threshold: 0.72,
    auto_confirm_exact_moves: autoConfirmExactMoves.value,
  };
}

function applyPreset(preset: "strict" | "clean_temp" | "docs_only" | "images_only") {
  if (preset === "strict") {
    includeGlobsText.value = "";
    excludeGlobsText.value = "";
    minKbText.value = "";
    maxKbText.value = "";
    ignoreHiddenFiles.value = false;
    caseInsensitivePaths.value = false;
    detectCrossDirMoves.value = true;
    detectSimilarRenames.value = true;
    autoConfirmExactMoves.value = false;
  } else if (preset === "clean_temp") {
    includeGlobsText.value = "";
    excludeGlobsText.value = "*.tmp, *.bak, *.log, ~$*, .DS_Store, Thumbs.db, **/__pycache__/**";
    ignoreHiddenFiles.value = true;
    caseInsensitivePaths.value = true;
    detectCrossDirMoves.value = true;
    detectSimilarRenames.value = true;
    autoConfirmExactMoves.value = true;
  } else if (preset === "docs_only") {
    includeGlobsText.value = "*.pdf, *.docx, *.xlsx, *.pptx, *.csv, *.txt, *.md";
    excludeGlobsText.value = "~$*, *.tmp";
    ignoreHiddenFiles.value = true;
    detectCrossDirMoves.value = true;
    detectSimilarRenames.value = true;
  } else if (preset === "images_only") {
    includeGlobsText.value = "*.png, *.jpg, *.jpeg, *.webp, *.tif, *.tiff";
    excludeGlobsText.value = "Thumbs.db, .DS_Store";
    ignoreHiddenFiles.value = true;
    detectCrossDirMoves.value = true;
    autoConfirmExactMoves.value = true;
  }
  if (proposal.value && props.projectId) {
    void loadPreview();
  }
}

interface FlatTreeRow {
  rowKey: string;
  kind: "dir" | "file";
  depth: number;
  dirNode?: FolderTreeNode;
  fileItem?: FolderLeafItem;
}

const treeRoot = computed(() =>
  proposal.value ? buildFolderPairingTree(proposal.value) : null
);

const filterOptions = computed<SegmentOption[]>(() => {
  const c = treeRoot.value?.counts;
  const opts: SegmentOption[] = [
    {
      value: "all",
      label: "全部",
      badge: c ? c.confirmed + c.pending + c.old_only + c.new_only : "",
    },
    { value: "confirmed", label: "已配对", badge: c ? c.confirmed : "" },
    { value: "pending", label: "待确认", badge: c ? c.pending : "" },
    { value: "old_only", label: "仅旧目录", badge: c ? c.old_only : "" },
    { value: "new_only", label: "仅新目录", badge: c ? c.new_only : "" },
  ];
  if (c && c.excluded > 0) {
    opts.push({ value: "excluded", label: "规则已排除", badge: c.excluded });
  }
  return opts;
});

function leafVisible(f: FolderLeafItem, filter: "all" | FolderNodeStatus): boolean {
  if (filter === "all") {
    if (f.status === "excluded") return false;
  } else if (f.status !== filter) {
    return false;
  }
  if (hideIdentical.value && f.status === "confirmed" && f.sameContent && f.moveKind === "NONE") {
    return false;
  }
  return true;
}

function nodeHasVisible(node: FolderTreeNode, filter: "all" | FolderNodeStatus): boolean {
  for (let i = 0; i < node.files.length; i += 1) {
    if (leafVisible(node.files[i], filter)) return true;
  }
  for (let i = 0; i < node.children.length; i += 1) {
    if (nodeHasVisible(node.children[i], filter)) return true;
  }
  return false;
}

const flatRows = computed<FlatTreeRow[]>(() => {
  if (!treeRoot.value) return [];
  const rows: FlatTreeRow[] = [];
  const filter = statusFilter.value;

  function walk(node: FolderTreeNode) {
    if (node.path !== "") {
      if (!nodeHasVisible(node, filter)) return;
      rows.push({
        rowKey: `dir::${node.path}`,
        kind: "dir",
        depth: node.depth - 1,
        dirNode: node,
      });
      if (collapsedDirs.value[node.path]) return;
    }

    for (let i = 0; i < node.children.length; i += 1) {
      walk(node.children[i]);
    }

    for (let i = 0; i < node.files.length; i += 1) {
      const f = node.files[i];
      if (!leafVisible(f, filter)) continue;
      rows.push({
        rowKey: `file::${f.key}`,
        kind: "file",
        depth: node.depth,
        fileItem: f,
      });
    }
  }

  walk(treeRoot.value);
  return rows;
});

const highConfidencePendingCount = computed(() => {
  if (!proposal.value) return 0;
  return proposal.value.pending_pairings.filter(
    (p) => p.same_content || (typeof p.similarity === "number" && p.similarity >= 0.85)
  ).length;
});

function selectHighConfidencePending() {
  if (!proposal.value) return;
  const list: PairingEntry[] = proposal.value.pending_pairings;
  const next = { ...selectedPending.value };
  const usedOld = new Set<string>();
  const usedNew = new Set<string>();
  for (let i = 0; i < list.length; i += 1) {
    const entry = list[i];
    const key = `${entry.old_file_id}::${entry.new_file_id}`;
    if (next[key]) {
      usedOld.add(entry.old_file_id);
      usedNew.add(entry.new_file_id);
    }
  }
  for (let i = 0; i < list.length; i += 1) {
    const entry = list[i];
    const highConf =
      entry.same_content || (typeof entry.similarity === "number" && entry.similarity >= 0.85);
    if (!highConf) continue;
    if (usedOld.has(entry.old_file_id) || usedNew.has(entry.new_file_id)) continue;
    next[`${entry.old_file_id}::${entry.new_file_id}`] = true;
    usedOld.add(entry.old_file_id);
    usedNew.add(entry.new_file_id);
  }
  selectedPending.value = next;
}

function toggleDir(path: string) {
  collapsedDirs.value = {
    ...collapsedDirs.value,
    [path]: !collapsedDirs.value[path],
  };
}

function formatBytes(n?: number | null): string {
  if (n === undefined || n === null) return "";
  if (n < 1024) return `${n} B`;
  if (n < 1024 * 1024) return `${(n / 1024).toFixed(1)} KB`;
  return `${(n / (1024 * 1024)).toFixed(2)} MB`;
}

function leafBadge(item: FolderLeafItem): { cls: string; label: string } {
  if (item.status === "excluded") {
    return { cls: "neutral", label: "规则已排除" };
  }
  if (item.status === "old_only") {
    return { cls: "del", label: "仅旧目录" };
  }
  if (item.status === "new_only") {
    return { cls: "accent", label: "仅新目录" };
  }
  if (item.status === "pending") {
    if (item.sameContent) return { cls: "accent", label: "同内容移动候选" };
    if (item.moveKind && item.moveKind !== "NONE") return { cls: "gap", label: "移动/改名候选" };
    return { cls: "gap", label: "待人工确认" };
  }
  // confirmed
  if (item.moveKind && item.moveKind !== "NONE") {
    return {
      cls: item.sameContent ? "accent" : "mod",
      label: item.sameContent ? "跨目录原样移动" : "移动且有变动",
    };
  }
  if (item.sameContent) {
    return { cls: "add", label: "字节完全一致" };
  }
  return { cls: "mod", label: "内容有变动" };
}

function selectedManualPairs(): Array<{ old_file_id: string; new_file_id: string }> {
  if (!proposal.value) return [];
  return proposal.value.pending_pairings
    .filter((p) => selectedPending.value[`${p.old_file_id}::${p.new_file_id}`])
    .map((p) => ({ old_file_id: p.old_file_id, new_file_id: p.new_file_id }));
}

async function loadPreview() {
  if (!props.projectId) return;
  loading.value = true;
  errorMsg.value = null;
  syncNote.value = null;
  try {
    proposal.value = await api.previewPairings(props.projectId, buildRulesPayload());
    selectedPending.value = {};
    collapsedDirs.value = {};
    if (statusFilter.value === "excluded" && !(proposal.value.rule_stats?.excluded_total)) {
      statusFilter.value = "all";
    }
  } catch (err) {
    errorMsg.value = err instanceof Error ? err.message : String(err);
  } finally {
    loading.value = false;
  }
}

async function confirmAndFreeze() {
  if (!props.projectId || !proposal.value) return;
  loading.value = true;
  errorMsg.value = null;
  try {
    const res = await api.confirmPairings(
      props.projectId,
      selectedManualPairs(),
      buildRulesPayload()
    );
    proposal.value = res;
    confirmedVersion.value = res.pairing_version ?? null;
    if (res.pairing_version) {
      emit("pairing-confirmed", res.pairing_version);
    }
  } catch (err) {
    errorMsg.value = err instanceof Error ? err.message : String(err);
  } finally {
    loading.value = false;
  }
}

async function exportSync(format: SyncManifestFormat) {
  if (!props.projectId || exportingSync.value) return;
  exportingSync.value = true;
  errorMsg.value = null;
  syncNote.value = null;
  try {
    await api.downloadSyncManifest(props.projectId, {
      direction: syncDirection.value,
      format,
      confirmedPairs: selectedManualPairs(),
      rules: buildRulesPayload(),
    });
    syncNote.value = `已导出 ${format.toUpperCase()} 文件夹同步行动清单（不修改本地原盘，仅供核验执行）。`;
  } catch (err) {
    errorMsg.value = err instanceof Error ? err.message : String(err);
  } finally {
    exportingSync.value = false;
  }
}
</script>

<template>
  <div style="display: flex; flex-direction: column; gap: 16px">
    <div class="page-header">
      <div>
        <h1 class="page-title">目录配对树与高级规则</h1>
        <p class="page-subtitle">
          支持通配符过滤、文件大小阈值、跨子目录移动/重命名智能识别、SHA-256 秒级判同与离线同步清单导出
        </p>
      </div>
      <div class="row">
        <button type="button" class="btn ghost" @click="rulesPanelOpen = !rulesPanelOpen">
          <SfIcon name="sliders" :size="14" />
          <span>{{ rulesPanelOpen ? "收起规则" : "对比规则" }}</span>
        </button>
        <button type="button" class="btn" :disabled="!projectId || loading" @click="loadPreview">
          <SfIcon name="refresh" :size="14" />
          <span>{{ loading ? "扫描中…" : "应用规则并扫描" }}</span>
        </button>
        <button
          type="button"
          class="btn primary"
          :disabled="!proposal || loading"
          @click="confirmAndFreeze"
        >
          <SfIcon name="lock" :size="14" />
          <span>确认并冻结配对版本</span>
        </button>
      </div>
    </div>

    <!-- Advanced Folder Rules Panel -->
    <section v-if="rulesPanelOpen" class="surface-compact rules-panel">
      <div class="rules-head">
        <div class="row" style="gap: 8px; flex-wrap: wrap">
          <span class="rules-title">高级过滤与移动检测规则</span>
          <button type="button" class="btn sm ghost" @click="applyPreset('strict')">默认严格</button>
          <button type="button" class="btn sm ghost" @click="applyPreset('clean_temp')">
            忽略临时/系统文件
          </button>
          <button type="button" class="btn sm ghost" @click="applyPreset('docs_only')">
            仅文档与表格
          </button>
          <button type="button" class="btn sm ghost" @click="applyPreset('images_only')">
            仅图片素材
          </button>
        </div>
      </div>

      <div class="rules-inputs-grid">
        <div class="field-group">
          <label for="folder-include-globs" class="field-label">仅包含通配符（逗号分隔，留空为全部）</label>
          <input
            id="folder-include-globs"
            v-model="includeGlobsText"
            name="folder_include_globs"
            class="input"
            placeholder="例如：*.pdf, *.docx, docs/**"
          />
        </div>

        <div class="field-group">
          <label for="folder-exclude-globs" class="field-label">排除通配符（忽略临时文件/目录）</label>
          <input
            id="folder-exclude-globs"
            v-model="excludeGlobsText"
            name="folder_exclude_globs"
            class="input"
            placeholder="例如：*.tmp, ~$*, .DS_Store, **/cache/**"
          />
        </div>

        <div class="field-group size-pair">
          <div>
            <label for="folder-min-kb" class="field-label">最小大小 (KB)</label>
            <input
              id="folder-min-kb"
              v-model="minKbText"
              name="folder_min_kb"
              type="number"
              min="0"
              class="input"
              placeholder="不限"
            />
          </div>
          <div>
            <label for="folder-max-kb" class="field-label">最大大小 (KB)</label>
            <input
              id="folder-max-kb"
              v-model="maxKbText"
              name="folder_max_kb"
              type="number"
              min="0"
              class="input"
              placeholder="不限"
            />
          </div>
        </div>
      </div>

      <div class="rules-toggles">
        <label for="rule-ignore-hidden" class="rule-check">
          <input
            id="rule-ignore-hidden"
            v-model="ignoreHiddenFiles"
            name="rule_ignore_hidden"
            type="checkbox"
          />
          <span>忽略隐藏与 Office 锁文件 (.git / .DS_Store / ~$*)</span>
        </label>
        <label for="rule-icase" class="rule-check">
          <input
            id="rule-icase"
            v-model="caseInsensitivePaths"
            name="rule_icase"
            type="checkbox"
          />
          <span>路径忽略大小写自动配对</span>
        </label>
        <label for="rule-cross-moves" class="rule-check">
          <input
            id="rule-cross-moves"
            v-model="detectCrossDirMoves"
            name="rule_cross_moves"
            type="checkbox"
          />
          <span>跨子目录移动检测 (SHA-256 / 同名)</span>
        </label>
        <label for="rule-similar-renames" class="rule-check">
          <input
            id="rule-similar-renames"
            v-model="detectSimilarRenames"
            name="rule_similar_renames"
            type="checkbox"
          />
          <span>高相似文件名改名候选识别</span>
        </label>
        <label for="rule-auto-exact-moves" class="rule-check">
          <input
            id="rule-auto-exact-moves"
            v-model="autoConfirmExactMoves"
            name="rule_auto_exact_moves"
            type="checkbox"
          />
          <span>1对1完全同内容移动自动确认</span>
        </label>
      </div>
    </section>

    <div v-if="errorMsg" class="banner error" role="alert">
      <SfIcon name="alert" :size="16" />
      <span>{{ errorMsg }}</span>
    </div>
    <div v-if="syncNote" class="banner info">
      <SfIcon name="check-circle" :size="16" />
      <span>{{ syncNote }}</span>
    </div>

    <div v-if="confirmedVersion" class="banner info">
      <SfIcon name="check-circle" :size="16" />
      <span style="flex: 1">
        已冻结目录配对版本 <strong class="tabular">v{{ confirmedVersion }}</strong>，现在可以返回快速比对启动目录深度找异。
      </span>
      <button type="button" class="btn sm primary" @click="emit('back-to-compare')">
        返回启动比对
      </button>
    </div>

    <section v-if="!proposal" class="surface empty-state">
      <div class="empty-icon-wrap">
        <SfIcon name="folder-tree" :size="24" />
      </div>
      <h2 class="empty-title">尚未生成目录配对树</h2>
      <p class="empty-desc">
        先在「快速比对 → 文件夹对比」导入旧目录与新目录文件，再配置上方规则并点击「应用规则并扫描」。
      </p>
      <div class="row">
        <button type="button" class="btn" @click="emit('back-to-compare')">导入目录文件</button>
        <button type="button" class="btn primary" :disabled="!projectId || loading" @click="loadPreview">
          立即扫描配对
        </button>
      </div>
    </section>

    <template v-else>
      <!-- Directory Stats Strip + Sync Manifest Exporter -->
      <section v-if="proposal.rule_stats" class="surface-compact stats-sync-bar">
        <div class="row" style="gap: 8px; flex-wrap: wrap">
          <span class="pill add tabular">字节一致 {{ proposal.rule_stats.identical_pairs }}</span>
          <span class="pill mod tabular">内容变动 {{ proposal.rule_stats.modified_pairs }}</span>
          <span
            v-if="proposal.rule_stats.moved_or_renamed_count"
            class="pill accent tabular"
          >
            移动/改名 {{ proposal.rule_stats.moved_or_renamed_count }}
          </span>
          <span class="pill gap tabular">待确认 {{ proposal.rule_stats.pending_count }}</span>
          <span class="pill del tabular">仅旧 {{ proposal.rule_stats.unpaired_old_count }}</span>
          <span class="pill accent tabular">仅新 {{ proposal.rule_stats.unpaired_new_count }}</span>
          <span
            v-if="proposal.rule_stats.excluded_total"
            class="pill neutral tabular"
          >
            规则已排除 {{ proposal.rule_stats.excluded_total }}
          </span>
        </div>

        <div class="row" style="gap: 6px; flex-wrap: wrap">
          <label for="sync-direction-select" class="sr-only">同步清单方向</label>
          <select
            id="sync-direction-select"
            v-model="syncDirection"
            name="sync_direction"
            class="select sm"
          >
            <option value="mirror_old_to_new">同步策略：以旧为准 → 新</option>
            <option value="mirror_new_to_old">同步策略：以新为准 → 旧</option>
            <option value="audit_diff_only">同步策略：仅差异审计清单</option>
          </select>
          <button
            type="button"
            class="btn sm"
            :disabled="exportingSync"
            @click="exportSync('csv')"
          >
            <SfIcon name="download" :size="13" />
            <span>CSV 清单</span>
          </button>
          <button
            type="button"
            class="btn sm"
            :disabled="exportingSync"
            @click="exportSync('markdown')"
          >
            <SfIcon name="file" :size="13" />
            <span>Markdown 清单</span>
          </button>
          <button
            type="button"
            class="btn sm ghost"
            :disabled="exportingSync"
            @click="exportSync('json')"
          >
            <span>JSON</span>
          </button>
        </div>
      </section>

      <section class="surface">
        <div class="section-head" style="flex-wrap: wrap; gap: 10px">
          <SegmentedControl
            :model-value="statusFilter"
            :options="filterOptions"
            size="sm"
            aria-label="目录树状态筛选"
            @update:model-value="(v) => (statusFilter = v as 'all' | FolderNodeStatus)"
          />
          <div class="row" style="gap: 12px; flex-wrap: wrap">
            <label for="folder-hide-identical" class="rule-check">
              <input
                id="folder-hide-identical"
                v-model="hideIdentical"
                name="folder_hide_identical"
                type="checkbox"
              />
              <span>隐藏字节完全一致项</span>
            </label>
            <button
              v-if="highConfidencePendingCount > 0"
              type="button"
              class="btn sm"
              @click="selectHighConfidencePending"
            >
              <SfIcon name="check" :size="12" />
              <span>勾选高置信移动/改名 ({{ highConfidencePendingCount }})</span>
            </button>
            <span class="muted tabular">共展示 {{ flatRows.length }} 项</span>
          </div>
        </div>

        <div class="finder-tree">
          <div class="tree-header">
            <div>目录与旧版路径 (old)</div>
            <div>状态 / 规则与依据</div>
            <div>新版路径 (new)</div>
          </div>

          <div v-if="!flatRows.length" class="empty-state" style="padding: 32px 16px">
            <div class="muted">当前筛选条件下无目录项。</div>
          </div>

          <div
            v-for="row in flatRows"
            :key="row.rowKey"
            class="tree-row"
            :class="[row.kind, row.fileItem ? row.fileItem.status : '']"
          >
            <!-- Directory Row -->
            <template v-if="row.kind === 'dir' && row.dirNode">
              <button
                type="button"
                class="dir-toggle"
                :style="{ paddingLeft: `${row.depth * 18 + 8}px` }"
                @click="toggleDir(row.dirNode.path)"
              >
                <SfIcon
                  :name="collapsedDirs[row.dirNode.path] ? 'chevron-right' : 'chevron-down'"
                  :size="13"
                />
                <SfIcon name="folder" :size="15" style="color: var(--accent)" />
                <span class="dir-name">{{ row.dirNode.name }}</span>
              </button>
              <div class="row" style="gap: 6px; flex-wrap: wrap">
                <span v-if="row.dirNode.counts.modified" class="pill mod tabular">
                  变动 {{ row.dirNode.counts.modified }}
                </span>
                <span v-if="row.dirNode.counts.identical" class="pill add tabular">
                  一致 {{ row.dirNode.counts.identical }}
                </span>
                <span v-if="row.dirNode.counts.pending" class="pill gap tabular">
                  待定 {{ row.dirNode.counts.pending }}
                </span>
                <span v-if="row.dirNode.counts.old_only" class="pill del tabular">
                  仅旧 {{ row.dirNode.counts.old_only }}
                </span>
                <span v-if="row.dirNode.counts.new_only" class="pill accent tabular">
                  仅新 {{ row.dirNode.counts.new_only }}
                </span>
                <span v-if="row.dirNode.counts.excluded" class="pill neutral tabular">
                  排除 {{ row.dirNode.counts.excluded }}
                </span>
              </div>
              <div class="muted">{{ row.dirNode.path }}</div>
            </template>

            <!-- File Leaf Row -->
            <template v-else-if="row.fileItem">
              <div
                class="file-cell"
                :style="{ paddingLeft: `${row.depth * 18 + 12}px` }"
              >
                <input
                  v-if="row.fileItem.status === 'pending'"
                  :id="'pair-check-' + row.fileItem.key"
                  :name="'pair_check_' + row.fileItem.key"
                  v-model="selectedPending[row.fileItem.key]"
                  type="checkbox"
                  aria-label="确认该配对候选"
                />
                <SfIcon name="file" :size="14" style="color: var(--ink-tertiary)" />
                <span class="mono" style="font-size: 12.5px">
                  {{ row.fileItem.oldRelpath || "—" }}
                </span>
                <span v-if="row.fileItem.oldBytes != null" class="size-tag tabular">
                  {{ formatBytes(row.fileItem.oldBytes) }}
                </span>
              </div>

              <div class="row" style="gap: 6px; flex-wrap: wrap">
                <span class="pill" :class="leafBadge(row.fileItem).cls">
                  {{ leafBadge(row.fileItem).label }}
                </span>
                <span
                  v-if="row.fileItem.similarity && row.fileItem.status === 'pending'"
                  class="pill neutral tabular"
                >
                  置信 {{ Math.round(row.fileItem.similarity * 100) }}%
                </span>
                <span
                  v-if="row.fileItem.excludeReason || row.fileItem.reasonLabel || row.fileItem.reason"
                  class="muted"
                  style="font-size: 11.5px"
                >
                  {{ row.fileItem.excludeReason || row.fileItem.reasonLabel || row.fileItem.reason }}
                </span>
              </div>

              <div class="file-cell">
                <span class="mono" style="font-size: 12.5px; color: var(--ink-primary)">
                  {{ row.fileItem.newRelpath || "—" }}
                </span>
                <span v-if="row.fileItem.newBytes != null" class="size-tag tabular">
                  {{ formatBytes(row.fileItem.newBytes) }}
                </span>
              </div>
            </template>
          </div>
        </div>
      </section>
    </template>
  </div>
</template>

<style scoped>
.rules-panel {
  display: flex;
  flex-direction: column;
  gap: 12px;
}

.rules-head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  flex-wrap: wrap;
  gap: 8px;
}

.rules-title {
  font-size: 13px;
  font-weight: 600;
  color: var(--ink-primary);
}

.rules-inputs-grid {
  display: grid;
  grid-template-columns: repeat(auto-fit, minmax(220px, 1fr));
  gap: 10px 14px;
}

.rules-inputs-grid .input {
  width: 100%;
  min-width: 0;
  box-sizing: border-box;
}

.field-group {
  display: flex;
  flex-direction: column;
  gap: 4px;
  min-width: 0;
}

.field-label {
  font-size: 11.5px;
  font-weight: 500;
  color: var(--ink-secondary);
}

.size-pair {
  display: grid;
  grid-template-columns: minmax(0, 1fr) minmax(0, 1fr);
  gap: 8px;
}

.size-pair > div {
  min-width: 0;
}

.rules-toggles {
  display: flex;
  flex-wrap: wrap;
  gap: 8px 18px;
  padding-top: 2px;
}

.rule-check {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  font-size: 12.5px;
  color: var(--ink-primary);
  cursor: pointer;
  user-select: none;
}

.stats-sync-bar {
  display: flex;
  align-items: center;
  justify-content: space-between;
  flex-wrap: wrap;
  gap: 10px;
}

.sr-only {
  position: absolute;
  width: 1px;
  height: 1px;
  padding: 0;
  margin: -1px;
  overflow: hidden;
  clip: rect(0, 0, 0, 0);
  white-space: nowrap;
  border: 0;
}

.finder-tree {
  border: 1px solid var(--border-hairline);
  border-radius: var(--radius-md);
  overflow: hidden;
}

.tree-header {
  display: grid;
  grid-template-columns: minmax(0, 1.3fr) minmax(200px, 0.95fr) minmax(0, 1.15fr);
  gap: 12px;
  padding: 9px 14px;
  background: var(--bg-well-subtle);
  border-bottom: 1px solid var(--border-hairline);
  font-size: 11.5px;
  font-weight: 600;
  color: var(--ink-tertiary);
}

.tree-row {
  display: grid;
  grid-template-columns: minmax(0, 1.3fr) minmax(200px, 0.95fr) minmax(0, 1.15fr);
  gap: 12px;
  padding: 9px 14px;
  align-items: center;
  border-bottom: 1px solid var(--border-subtle);
  transition: background-color 100ms ease;
}

.tree-row:last-child {
  border-bottom: none;
}

.tree-row:hover {
  background: var(--bg-surface-hover);
}

.tree-row.dir {
  background: var(--bg-well-subtle);
}

.tree-row.pending {
  background: var(--gap-bg);
}

.tree-row.excluded {
  opacity: 0.65;
}

.dir-toggle {
  appearance: none;
  border: none;
  background: transparent;
  color: var(--ink-primary);
  font-size: 13px;
  font-weight: 600;
  cursor: pointer;
  display: inline-flex;
  align-items: center;
  gap: 7px;
  text-align: left;
  padding: 2px 0;
}

.file-cell {
  display: flex;
  align-items: center;
  gap: 8px;
  min-width: 0;
  word-break: break-all;
}

.size-tag {
  font-size: 11px;
  color: var(--ink-tertiary);
  white-space: nowrap;
}

@media (max-width: 900px) {
  .tree-header,
  .tree-row {
    grid-template-columns: minmax(0, 1fr);
    gap: 6px;
  }
}
</style>
