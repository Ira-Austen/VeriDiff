<script setup lang="ts">
import { computed, ref } from "vue";
import { api } from "../api/client";
import type {
  CapabilitiesResponse,
  CompareMode,
  CorpusVersionRecord,
  FileRole,
  FolderGroup,
  MineruTier,
  SmartTierUpgradeMode,
  ProjectFileRecord,
} from "../types/api";
import SegmentedControl, { type SegmentOption } from "./ui/SegmentedControl.vue";
import SfIcon from "./ui/SfIcon.vue";

const props = defineProps<{
  projectId: string | null;
  files: ProjectFileRecord[];
  capabilities: CapabilitiesResponse | null;
  activePairingVersion: number | null;
  frozenCorpusVersions: CorpusVersionRecord[];
  ensureProject: () => Promise<string>;
}>();

const emit = defineEmits<{
  (e: "files-updated"): void;
  (e: "job-launched", payload: { jobId: string; status: string; resultId: string | null }): void;
  (e: "go-pairings"): void;
}>();

type WorkbenchLens = "1v1" | "nvn" | "folder" | "corpus";

const workbenchLens = ref<WorkbenchLens>("1v1");
const nvnSubMode = ref<"all_to_all" | "one_to_many">("all_to_all");
const profileId = ref("contract_diff");
const selectedChannels = ref<string[]>(["text", "critical_fields", "visual"]);
const selectedCorpusVersionId = ref<string>("");

const uploading = ref(false);
const launching = ref(false);
const errorMsg = ref<string | null>(null);
const statusNote = ref<string | null>(null);
const dragTarget = ref<string | null>(null);
const mineruTier = ref<MineruTier>("auto");
const smartTierUpgrade = ref<SmartTierUpgradeMode>("auto");
const excludePhrasesRaw = ref("");

const availableMineruTiers = computed(() => {
  const tiers = props.capabilities?.mineru?.available_tiers;
  return new Set(tiers && tiers.length ? tiers : ["flash", "basic"]);
});

const vlmAvailable = computed(() => Boolean(props.capabilities?.mineru?.vlm_available));

const compareMode = computed<CompareMode>(() => {
  if (workbenchLens.value === "1v1") return "pair_diff";
  if (workbenchLens.value === "nvn") return nvnSubMode.value;
  if (workbenchLens.value === "folder") return "folder_pair_diff";
  return "corpus_search";
});

const lensOptions: SegmentOption[] = [
  { value: "1v1", label: "1v1 差异比对", icon: "compare" },
  { value: "nvn", label: "NvN 批量查重", icon: "layers" },
  { value: "folder", label: "文件夹对比", icon: "folder-tree" },
  { value: "corpus", label: "历史库检索", icon: "library" },
];

const nvnOptions: SegmentOption[] = [
  { value: "all_to_all", label: "多对多互查 (NvN)" },
  { value: "one_to_many", label: "一对多基准查重 (1vN)" },
];

const allChannelOptions = [
  { id: "text", label: "正文原文" },
  { id: "table", label: "表格单元格" },
  { id: "critical_fields", label: "关键字段" },
  { id: "visual", label: "视觉与版面" },
  { id: "header_footer", label: "独立页眉页脚" },
  { id: "semantic", label: "语义扩展" },
];

const refFiles = computed(() => props.files.filter((f) => f.role === "reference"));
const targetFiles = computed(() => props.files.filter((f) => f.role === "target"));
const excludeFiles = computed(() => props.files.filter((f) => f.role === "exclude"));
const oldFolderFiles = computed(() => props.files.filter((f) => f.folder_group === "old"));
const newFolderFiles = computed(() => props.files.filter((f) => f.folder_group === "new"));

const parsedExcludePhrases = computed(() =>
  excludePhrasesRaw.value
    .split(/[\n;；]+/)
    .map((s) => s.trim())
    .filter((s) => s.length > 0)
);

const excludeHint = computed(() => {
  if (profileId.value === "bidding") {
    return "可上传本项目招标文件或评分表模板，自动扣除公共条款";
  }
  if (profileId.value === "academic_report") {
    return "可上传题目、实验指导书或论文模板，仅比对作答正文";
  }
  return "可上传公共基准文档或范本，比对时自动扣除重合部分";
});

const slotA = computed(() => refFiles.value[0] || null);
const slotB = computed(() => targetFiles.value[0] || null);

const imageExts = ["jpg", "jpeg", "png", "webp", "tif", "tiff", "image"];
const parserFormats = ["pdf", "ofd", "jpg", "jpeg", "png", "webp", "tif", "tiff", "image"];

const isAllImages = computed(
  () =>
    props.files.length > 0 &&
    props.files.every((f) => imageExts.indexOf(f.detected_format.toLowerCase()) !== -1)
);

const needsParser = computed(
  () =>
    selectedChannels.value.some(
      (ch) => ch === "text" || ch === "critical_fields" || ch === "header_footer"
    ) &&
    (compareMode.value === "corpus_search" ||
      props.files.some((f) => parserFormats.indexOf(f.detected_format.toLowerCase()) !== -1))
);

const parserBlocked = computed(
  () => needsParser.value && !(props.capabilities && props.capabilities.mineru?.available)
);

const inputIssue = computed(() => {
  switch (compareMode.value) {
    case "pair_diff":
      return slotA.value && slotB.value
        ? ""
        : "请在左右两侧各放入 1 份文件（基准 A 与目标 B）";
    case "all_to_all":
      return targetFiles.value.length >= 2 && refFiles.value.length === 0
        ? ""
        : "请放入至少 2 份目标文件（且不设基准角色）";
    case "one_to_many":
      return refFiles.value.length >= 1 && targetFiles.value.length >= 1
        ? ""
        : "请至少指定 1 份基准文件与 1 份目标文件";
    case "corpus_search":
      if (!selectedCorpusVersionId.value) return "请先选择已冻结的历史库版本";
      return targetFiles.value.length >= 1 && refFiles.value.length === 0
        ? ""
        : "请放入待检索的目标文件（历史库自动作为基准）";
    case "folder_pair_diff":
      if (props.activePairingVersion === null) return "请先进入「目录配对」确认并冻结配对版本";
      return oldFolderFiles.value.length > 0 &&
        newFolderFiles.value.length > 0 &&
        refFiles.value.every((f) => f.folder_group === "old") &&
        targetFiles.value.every((f) => f.folder_group === "new")
        ? ""
        : "请分别导入旧目录与新目录文件";
  }
});

const canRun = computed(
  () => !uploading.value && !launching.value && !inputIssue.value && !parserBlocked.value
);

function formatBytes(n: number): string {
  if (n < 1024) return `${n} B`;
  if (n < 1024 * 1024) return `${(n / 1024).toFixed(1)} KB`;
  return `${(n / (1024 * 1024)).toFixed(2)} MB`;
}

function isChannelAvailable(channelId: string): boolean {
  if (!props.capabilities) return true;
  const flag = props.capabilities.channels[channelId];
  return flag ? flag.available : true;
}

function channelTooltip(channelId: string): string {
  const reason = props.capabilities?.channels[channelId]?.reason;
  if (reason === "TABLE_CELL_COMPARISON_NOT_IMPLEMENTED") {
    return "表格文字已随正文解析，独立单元格通道暂未开放";
  }
  if (!isChannelAvailable(channelId)) return reason || "可选扩展未安装";
  return "点击启用或关闭此检查通道";
}

function applyProfileChannels() {
  const channels = props.capabilities?.profile_channels?.[profileId.value];
  if (channels && channels.length) {
    selectedChannels.value = channels.slice();
  }
}

function onLensChange(next: string) {
  workbenchLens.value = next as WorkbenchLens;
  const isDiff = next === "1v1" || next === "folder";
  if (isDiff && profileId.value !== "contract_diff") {
    profileId.value = "contract_diff";
    applyProfileChannels();
  } else if (!isDiff && profileId.value === "contract_diff") {
    profileId.value = isAllImages.value ? "archive_dedup" : "general";
    applyProfileChannels();
  }
  // If user enters NvN all_to_all with pure images and MinerU isn't available, auto-select visual
  if (
    isAllImages.value &&
    !(props.capabilities && props.capabilities.mineru?.available)
  ) {
    selectedChannels.value = ["visual"];
  }
}

function toggleChannel(ch: string) {
  if (!isChannelAvailable(ch)) return;
  const cur = new Set(selectedChannels.value);
  if (cur.has(ch)) {
    if (cur.size > 1) cur.delete(ch);
  } else {
    cur.add(ch);
  }
  selectedChannels.value = Array.from(cur);
}

async function uploadBatch(
  fileList: File[],
  role: FileRole,
  folderGroup: FolderGroup,
  replaceSingleSlot = false
) {
  if (!fileList.length) return;
  errorMsg.value = null;
  uploading.value = true;
  statusNote.value = `正在校验并导入 ${fileList.length} 个文件…`;
  try {
    const pid = await props.ensureProject();

    // In 1v1 slot replacement mode, soft-delete existing files of the same role first
    if (replaceSingleSlot) {
      const toRemove = props.files.filter((f) => f.role === role);
      for (let i = 0; i < toRemove.length; i += 1) {
        await api.deleteProjectFile(pid, toRemove[i].project_file_id);
      }
    }

    const listToUpload = replaceSingleSlot ? [fileList[0]] : fileList;
    for (let i = 0; i < listToUpload.length; i += 1) {
      const f = listToUpload[i];
      const prefix = folderGroup ? `${folderGroup}/` : "";
      const rel = f.webkitRelativePath ? `${prefix}${f.webkitRelativePath}` : `${prefix}${f.name}`;
      await api.uploadFileChunked(pid, f, { role, folderGroup, relpath: rel });
    }

    // Smart auto-channel selection for pure images or spreadsheet tables (XLSX/CSV)
    const allUploadedImages = listToUpload.every((f) => {
      const ext = f.name.split(".").pop()?.toLowerCase() || "";
      return imageExts.indexOf(ext) !== -1;
    });
    const hasUploadedTable = listToUpload.some((f) => {
      const ext = f.name.split(".").pop()?.toLowerCase() || "";
      return ext === "xlsx" || ext === "csv";
    });
    if (allUploadedImages && !(props.capabilities && props.capabilities.mineru?.available)) {
      selectedChannels.value = ["visual"];
    } else if (hasUploadedTable && selectedChannels.value.indexOf("table") === -1) {
      selectedChannels.value = [...selectedChannels.value, "table"];
    }

    statusNote.value = `已导入 ${listToUpload.length} 个文件。`;
    emit("files-updated");
  } catch (err) {
    errorMsg.value = err instanceof Error ? err.message : String(err);
    statusNote.value = null;
  } finally {
    uploading.value = false;
  }
}

function onInputChange(
  event: Event,
  role: FileRole,
  folderGroup: FolderGroup,
  replaceSingleSlot = false
) {
  const input = event.target as HTMLInputElement;
  if (!input.files || !input.files.length) return;
  const list = Array.from(input.files);
  input.value = "";
  void uploadBatch(list, role, folderGroup, replaceSingleSlot);
}

function onDrop(
  event: DragEvent,
  zoneId: string,
  role: FileRole,
  folderGroup: FolderGroup,
  replaceSingleSlot = false
) {
  event.preventDefault();
  if (dragTarget.value === zoneId) dragTarget.value = null;
  const list = event.dataTransfer?.files ? Array.from(event.dataTransfer.files) : [];
  if (!list.length) return;
  void uploadBatch(list, role, folderGroup, replaceSingleSlot);
}

async function swapSlots() {
  if (!props.projectId || !slotA.value || !slotB.value) return;
  errorMsg.value = null;
  try {
    await Promise.all([
      api.patchProjectFile(props.projectId, slotA.value.project_file_id, { role: "target" }),
      api.patchProjectFile(props.projectId, slotB.value.project_file_id, { role: "reference" }),
    ]);
    emit("files-updated");
  } catch (err) {
    errorMsg.value = err instanceof Error ? err.message : String(err);
  }
}

async function updateFileRole(f: ProjectFileRecord, role: FileRole) {
  if (!props.projectId) return;
  try {
    await api.patchProjectFile(props.projectId, f.project_file_id, { role });
    emit("files-updated");
  } catch (err) {
    errorMsg.value = err instanceof Error ? err.message : String(err);
  }
}

async function removeFile(f: ProjectFileRecord) {
  if (!props.projectId) return;
  errorMsg.value = null;
  try {
    await api.deleteProjectFile(props.projectId, f.project_file_id);
    emit("files-updated");
  } catch (err) {
    errorMsg.value = err instanceof Error ? err.message : String(err);
  }
}

async function normalizeRolesForAllToAll() {
  if (!props.projectId) return;
  const refs = refFiles.value;
  for (let i = 0; i < refs.length; i += 1) {
    await api.patchProjectFile(props.projectId, refs[i].project_file_id, { role: "target" });
  }
  emit("files-updated");
}

async function launchJob() {
  if (!canRun.value) return;
  errorMsg.value = null;
  launching.value = true;
  statusNote.value = "正在提交离线比对任务…";
  try {
    const pid = await props.ensureProject();
    const activeFiles =
      compareMode.value === "pair_diff" && slotA.value && slotB.value
        ? [slotA.value, slotB.value]
        : props.files;
    const inputs = activeFiles.map((f) => ({
      project_file_id: f.project_file_id,
      role: f.role,
      scope: f.page_scope && f.page_scope.trim() ? { pages: f.page_scope.trim() } : {},
      selected_view: f.selected_view || "accepted",
    }));

    const ocrOverrides: Record<string, string> = {};
    if (mineruTier.value !== "auto") {
      ocrOverrides.tier = mineruTier.value;
    }
    if (smartTierUpgrade.value !== "auto") {
      ocrOverrides.smart_tier_upgrade = smartTierUpgrade.value;
    }
    const overridesObj: Record<string, unknown> = {};
    if (Object.keys(ocrOverrides).length) {
      overridesObj.ocr = ocrOverrides;
    }
    const isSimMode =
      compareMode.value === "all_to_all" ||
      compareMode.value === "one_to_many" ||
      compareMode.value === "corpus_search";
    if (isSimMode && (excludeFiles.value.length > 0 || parsedExcludePhrases.value.length > 0)) {
      overridesObj.matching = { template_exclusion: true };
      if (parsedExcludePhrases.value.length > 0) {
        overridesObj.exclude_phrases = parsedExcludePhrases.value;
      }
    }
    const overrides = Object.keys(overridesObj).length ? overridesObj : undefined;
    const accepted = await api.createJob(pid, {
      compare_mode: compareMode.value,
      profile_id: profileId.value,
      profile_version: 1,
      inputs,
      required_channels: selectedChannels.value,
      pairing_version: compareMode.value === "folder_pair_diff" ? props.activePairingVersion : null,
      corpus_version_id: compareMode.value === "corpus_search" ? selectedCorpusVersionId.value : null,
      ...(overrides ? { overrides } : {}),
      execute_sync: false,
    });
    statusNote.value = null;
    emit("job-launched", {
      jobId: accepted.job_id,
      status: accepted.status,
      resultId: accepted.result_id,
    });
  } catch (err) {
    errorMsg.value = err instanceof Error ? err.message : String(err);
    statusNote.value = null;
  } finally {
    launching.value = false;
  }
}
</script>

<template>
  <div class="compare-workbench">
    <!-- Top Header & Mode Switcher -->
    <div class="page-header">
      <div>
        <h1 class="page-title">快速比对</h1>
        <p class="page-subtitle">
          支持 PDF、DOCX、XLSX、PPTX、OFD、JPG / PNG / WebP / 多页 TIFF 与纯文本完全离线核查
        </p>
      </div>
      <SegmentedControl
        :model-value="workbenchLens"
        :options="lensOptions"
        aria-label="比对场景切换"
        @update:model-value="onLensChange"
      />
    </div>

    <div v-if="errorMsg" class="banner error" role="alert">
      <SfIcon name="alert" :size="16" />
      <span>{{ errorMsg }}</span>
    </div>

    <div v-if="parserBlocked" class="banner warning" role="status">
      <SfIcon name="alert" :size="16" />
      <span>
        当前环境未检测到本地 MinerU 解析引擎，对图片/PDF 可关闭「正文/关键字段」仅保留「视觉与版面」立即进行像素与仿射比对。
      </span>
      <button
        type="button"
        class="btn sm primary"
        style="margin-left: auto"
        @click="selectedChannels = ['visual']"
      >
        切换为纯视觉比对
      </button>
    </div>

    <!-- ================================================================
         LENS 1: 1v1 Dual-Slot Drop Stage
         ================================================================ -->
    <section v-if="workbenchLens === '1v1'" class="dual-stage">
      <!-- Slot A -->
      <div
        class="drop-well"
        :class="{ active: dragTarget === 'slotA', filled: Boolean(slotA) }"
        @dragover.prevent="dragTarget = 'slotA'"
        @dragleave="dragTarget === 'slotA' && (dragTarget = null)"
        @drop="(e) => onDrop(e, 'slotA', 'reference', null, true)"
      >
        <div class="slot-header">
          <span class="pill neutral">基准 / 旧版 A</span>
          <button
            v-if="slotA"
            type="button"
            class="btn icon-only ghost"
            title="移除文件"
            @click="removeFile(slotA)"
          >
            <SfIcon name="x" :size="14" />
          </button>
        </div>

        <template v-if="slotA">
          <div class="filled-file">
            <div class="file-glyph">
              <SfIcon
                :name="imageExts.indexOf(slotA.detected_format) !== -1 ? 'image' : 'file'"
                :size="24"
              />
            </div>
            <div class="filled-meta">
              <div class="filled-name" :title="slotA.display_name">{{ slotA.display_name }}</div>
              <div class="filled-sub tabular">
                <span class="pill accent">{{ slotA.detected_format.toUpperCase() }}</span>
                <span>{{ formatBytes(slotA.byte_length) }}</span>
              </div>
            </div>
          </div>

          <div class="slot-controls">
            <select
              v-if="slotA.detected_format === 'docx'"
              id="slot-a-docx-view"
              name="slot_a_docx_view"
              v-model="slotA.selected_view"
              class="select"
              style="min-height: 30px; font-size: 12px"
            >
              <option value="accepted">接受修订后视图</option>
              <option value="original">修订前原稿视图</option>
            </select>
            <input
              v-if="['pdf', 'tif', 'tiff'].indexOf(slotA.detected_format) !== -1"
              id="slot-a-page-scope"
              name="slot_a_page_scope"
              v-model="slotA.page_scope"
              class="input tabular"
              style="width: 118px; min-height: 30px; font-size: 12px"
              placeholder="页码如 1-20"
            />
            <label class="btn sm ghost" style="margin-left: auto">
              <span>替换文件</span>
              <input
                id="slot-a-replace-file"
                name="slot_a_replace_file"
                type="file"
                style="display: none"
                @change="(e) => onInputChange(e, 'reference', null, true)"
              />
            </label>
          </div>
        </template>

        <label v-else class="drop-empty">
          <div class="drop-icon">
            <SfIcon name="upload" :size="22" />
          </div>
          <div class="drop-headline">拖放基准文件或图片至此</div>
          <div class="muted">或点击选择本地文档 / 图像</div>
          <input
            id="slot-a-upload-file"
            name="slot_a_upload_file"
            type="file"
            style="display: none"
            @change="(e) => onInputChange(e, 'reference', null, true)"
          />
        </label>
      </div>

      <!-- Center Swap Button -->
      <div class="swap-col">
        <button
          type="button"
          class="swap-btn"
          title="互换 A / B 两侧文件"
          aria-label="互换左右文件"
          :disabled="!slotA || !slotB"
          @click="swapSlots"
        >
          <SfIcon name="swap" :size="16" />
        </button>
      </div>

      <!-- Slot B -->
      <div
        class="drop-well"
        :class="{ active: dragTarget === 'slotB', filled: Boolean(slotB) }"
        @dragover.prevent="dragTarget = 'slotB'"
        @dragleave="dragTarget === 'slotB' && (dragTarget = null)"
        @drop="(e) => onDrop(e, 'slotB', 'target', null, true)"
      >
        <div class="slot-header">
          <span class="pill accent">目标 / 新版 B</span>
          <button
            v-if="slotB"
            type="button"
            class="btn icon-only ghost"
            title="移除文件"
            @click="removeFile(slotB)"
          >
            <SfIcon name="x" :size="14" />
          </button>
        </div>

        <template v-if="slotB">
          <div class="filled-file">
            <div class="file-glyph accent">
              <SfIcon
                :name="imageExts.indexOf(slotB.detected_format) !== -1 ? 'image' : 'file'"
                :size="24"
              />
            </div>
            <div class="filled-meta">
              <div class="filled-name" :title="slotB.display_name">{{ slotB.display_name }}</div>
              <div class="filled-sub tabular">
                <span class="pill accent">{{ slotB.detected_format.toUpperCase() }}</span>
                <span>{{ formatBytes(slotB.byte_length) }}</span>
              </div>
            </div>
          </div>

          <div class="slot-controls">
            <select
              v-if="slotB.detected_format === 'docx'"
              id="slot-b-docx-view"
              name="slot_b_docx_view"
              v-model="slotB.selected_view"
              class="select"
              style="min-height: 30px; font-size: 12px"
            >
              <option value="accepted">接受修订后视图</option>
              <option value="original">修订前原稿视图</option>
            </select>
            <input
              v-if="['pdf', 'tif', 'tiff'].indexOf(slotB.detected_format) !== -1"
              id="slot-b-page-scope"
              name="slot_b_page_scope"
              v-model="slotB.page_scope"
              class="input tabular"
              style="width: 118px; min-height: 30px; font-size: 12px"
              placeholder="页码如 1-20"
            />
            <label class="btn sm ghost" style="margin-left: auto">
              <span>替换文件</span>
              <input
                id="slot-b-replace-file"
                name="slot_b_replace_file"
                type="file"
                style="display: none"
                @change="(e) => onInputChange(e, 'target', null, true)"
              />
            </label>
          </div>
        </template>

        <label v-else class="drop-empty">
          <div class="drop-icon accent">
            <SfIcon name="upload" :size="22" />
          </div>
          <div class="drop-headline">拖放目标文件或图片至此</div>
          <div class="muted">支持跨格式对比（如 PDF ↔ DOCX）</div>
          <input
            id="slot-b-upload-file"
            name="slot_b_upload_file"
            type="file"
            style="display: none"
            @change="(e) => onInputChange(e, 'target', null, true)"
          />
        </label>
      </div>
    </section>

    <!-- ================================================================
         LENS 2: NvN / 1vN Batch Pool
         ================================================================ -->
    <section v-else-if="workbenchLens === 'nvn'" class="surface">
      <div class="section-head">
        <h2 class="section-title">批量查重文件池</h2>
        <div class="row">
          <SegmentedControl
            :model-value="nvnSubMode"
            :options="nvnOptions"
            size="sm"
            aria-label="查重模式"
            @update:model-value="(v) => (nvnSubMode = v as 'all_to_all' | 'one_to_many')"
          />
          <button
            v-if="nvnSubMode === 'all_to_all' && refFiles.length > 0"
            type="button"
            class="btn sm tinted"
            @click="normalizeRolesForAllToAll"
          >
            将全部基准转为目标文件
          </button>
        </div>
      </div>

      <div
        class="batch-drop"
        :class="{ active: dragTarget === 'nvn' }"
        @dragover.prevent="dragTarget = 'nvn'"
        @dragleave="dragTarget === 'nvn' && (dragTarget = null)"
        @drop="(e) => onDrop(e, 'nvn', 'target', null, false)"
      >
        <SfIcon name="upload" :size="22" style="color: var(--accent)" />
        <div class="drop-headline">拖放多份图片或文档至此进行 NvN 查重</div>
        <div class="row" style="justify-content: center; margin-top: 6px">
          <label class="btn primary sm">
            <SfIcon name="plus" :size="13" />
            <span>选择多个文件</span>
            <input
              id="batch-upload-files"
              name="batch_upload_files"
              type="file"
              multiple
              style="display: none"
              @change="(e) => onInputChange(e, 'target', null, false)"
            />
          </label>
          <label class="btn sm">
            <SfIcon name="folder" :size="13" />
            <span>导入整个文件夹</span>
            <input
              id="batch-upload-dir"
              name="batch_upload_dir"
              type="file"
              multiple
              webkitdirectory
              style="display: none"
              @change="(e) => onInputChange(e, 'target', null, false)"
            />
          </label>
          <label class="btn sm ghost" :title="excludeHint">
            <span>添加排除基准{{ excludeFiles.length ? ` (${excludeFiles.length})` : "" }}</span>
            <input
              id="batch-upload-exclude"
              name="batch_upload_exclude"
              type="file"
              multiple
              style="display: none"
              @change="(e) => onInputChange(e, 'exclude', null, false)"
            />
          </label>
        </div>
        <div class="muted" style="font-size: 12px; margin-top: 8px">
          {{ excludeHint }}
        </div>
      </div>

      <div class="row" style="margin-top: 10px; gap: 8px; align-items: center">
        <label class="muted" for="exclude-phrases-input" style="font-size: 12px; white-space: nowrap">
          自定义排除短语（可选）
        </label>
        <input
          id="exclude-phrases-input"
          v-model="excludePhrasesRaw"
          type="text"
          class="input"
          style="flex: 1; min-height: 30px; font-size: 12.5px"
          placeholder="多个短语用分号分隔，如：保密声明；版权所有，未经许可不得转载"
        />
      </div>
    </section>

    <!-- ================================================================
         LENS 3: Dual Folder Drop Stage (folder_pair_diff)
         ================================================================ -->
    <section v-else-if="workbenchLens === 'folder'" class="dual-stage">
      <div
        class="drop-well"
        :class="{ active: dragTarget === 'folderOld', filled: oldFolderFiles.length > 0 }"
        @dragover.prevent="dragTarget = 'folderOld'"
        @dragleave="dragTarget === 'folderOld' && (dragTarget = null)"
        @drop="(e) => onDrop(e, 'folderOld', 'reference', 'old', false)"
      >
        <div class="slot-header">
          <span class="pill neutral">旧目录 (old) · {{ oldFolderFiles.length }} 份</span>
        </div>
        <div class="folder-drop-body">
          <SfIcon name="folder" :size="28" style="color: var(--ink-tertiary)" />
          <div class="drop-headline">导入旧版目录</div>
          <div class="row" style="justify-content: center">
            <label class="btn sm primary">
              <span>选择旧文件夹</span>
              <input
                id="folder-old-upload-dir"
                name="folder_old_upload_dir"
                type="file"
                multiple
                webkitdirectory
                style="display: none"
                @change="(e) => onInputChange(e, 'reference', 'old', false)"
              />
            </label>
            <label class="btn sm">
              <span>追加文件</span>
              <input
                id="folder-old-upload-files"
                name="folder_old_upload_files"
                type="file"
                multiple
                style="display: none"
                @change="(e) => onInputChange(e, 'reference', 'old', false)"
              />
            </label>
          </div>
        </div>
      </div>

      <div class="swap-col">
        <button
          type="button"
          class="swap-btn"
          title="前往目录配对树"
          aria-label="前往目录配对树"
          @click="emit('go-pairings')"
        >
          <SfIcon name="folder-tree" :size="16" />
        </button>
      </div>

      <div
        class="drop-well"
        :class="{ active: dragTarget === 'folderNew', filled: newFolderFiles.length > 0 }"
        @dragover.prevent="dragTarget = 'folderNew'"
        @dragleave="dragTarget === 'folderNew' && (dragTarget = null)"
        @drop="(e) => onDrop(e, 'folderNew', 'target', 'new', false)"
      >
        <div class="slot-header">
          <span class="pill accent">新目录 (new) · {{ newFolderFiles.length }} 份</span>
          <span v-if="activePairingVersion" class="pill add tabular">
            已冻结 v{{ activePairingVersion }}
          </span>
        </div>
        <div class="folder-drop-body">
          <SfIcon name="folder" :size="28" style="color: var(--accent)" />
          <div class="drop-headline">导入新版目录</div>
          <div class="row" style="justify-content: center">
            <label class="btn sm primary">
              <span>选择新文件夹</span>
              <input
                id="folder-new-upload-dir"
                name="folder_new_upload_dir"
                type="file"
                multiple
                webkitdirectory
                style="display: none"
                @change="(e) => onInputChange(e, 'target', 'new', false)"
              />
            </label>
            <label class="btn sm">
              <span>追加文件</span>
              <input
                id="folder-new-upload-files"
                name="folder_new_upload_files"
                type="file"
                multiple
                style="display: none"
                @change="(e) => onInputChange(e, 'target', 'new', false)"
              />
            </label>
          </div>
        </div>
      </div>
    </section>

    <!-- ================================================================
         LENS 4: Corpus Search
         ================================================================ -->
    <section v-else class="surface">
      <div class="section-head">
        <h2 class="section-title">常驻历史库检索</h2>
        <select v-model="selectedCorpusVersionId" class="select" style="min-width: 260px">
          <option value="">请选择已冻结的历史库版本…</option>
          <option
            v-for="cv in frozenCorpusVersions"
            :key="cv.corpus_version_id"
            :value="cv.corpus_version_id"
          >
            {{ cv.corpus_id }} · v{{ cv.version_number }} ({{ cv.corpus_version_id.slice(0, 10) }})
          </option>
        </select>
      </div>

      <div
        class="batch-drop"
        :class="{ active: dragTarget === 'corpus' }"
        @dragover.prevent="dragTarget = 'corpus'"
        @dragleave="dragTarget === 'corpus' && (dragTarget = null)"
        @drop="(e) => onDrop(e, 'corpus', 'target', null, false)"
      >
        <SfIcon name="upload" :size="22" style="color: var(--accent)" />
        <div class="drop-headline">拖放待查重的目标文档至此</div>
        <label class="btn sm primary" style="margin-top: 6px">
          <span>选择目标文档</span>
          <input
            id="corpus-upload-files"
            name="corpus_upload_files"
            type="file"
            multiple
            style="display: none"
            @change="(e) => onInputChange(e, 'target', null, false)"
          />
        </label>
      </div>
    </section>

    <!-- ================================================================
         Workspace File Table (shown for NvN / Folder / Corpus or when >2 files exist)
         ================================================================ -->
    <section
      v-if="files.length > 0 && (workbenchLens !== '1v1' || files.length > 2)"
      class="surface"
    >
      <div class="section-head">
        <h2 class="section-title">
          <span>工作区文件清单</span>
          <span class="pill neutral tabular">{{ files.length }}</span>
        </h2>
        <span v-if="statusNote" class="muted">{{ statusNote }}</span>
      </div>

      <div style="overflow-x: auto">
        <table class="apple-table">
          <thead>
            <tr>
              <th>文件</th>
              <th>格式</th>
              <th>大小</th>
              <th>角色</th>
              <th v-if="workbenchLens === 'folder'">目录组</th>
              <th>范围 / 视图</th>
              <th style="width: 56px; text-align: right">操作</th>
            </tr>
          </thead>
          <tbody>
            <tr v-for="f in files" :key="f.project_file_id">
              <td>
                <div class="row-nowrap">
                  <SfIcon
                    :name="imageExts.indexOf(f.detected_format) !== -1 ? 'image' : 'file'"
                    :size="15"
                    style="color: var(--ink-tertiary)"
                  />
                  <div style="min-width: 0">
                    <div style="font-weight: 500; color: var(--ink-primary)">
                      {{ f.display_name }}
                    </div>
                    <div
                      v-if="f.original_relpath && f.original_relpath !== f.display_name"
                      class="muted mono"
                      style="font-size: 11px"
                    >
                      {{ f.original_relpath }}
                    </div>
                  </div>
                </div>
              </td>
              <td>
                <span class="pill neutral">{{ f.detected_format.toUpperCase() }}</span>
              </td>
              <td class="tabular muted">{{ formatBytes(f.byte_length) }}</td>
              <td>
                <select
                  :id="'file-role-' + f.project_file_id"
                  :name="'file_role_' + f.project_file_id"
                  class="select"
                  aria-label="文件角色"
                  style="min-height: 28px; font-size: 12px; padding: 3px 8px"
                  :value="f.role"
                  @change="updateFileRole(f, ($event.target as HTMLSelectElement).value as FileRole)"
                >
                  <option value="target">目标 (target)</option>
                  <option value="reference">基准 (reference)</option>
                  <option value="exclude">排除模板 (exclude)</option>
                </select>
              </td>
              <td v-if="workbenchLens === 'folder'">
                <span class="pill" :class="f.folder_group === 'new' ? 'accent' : 'neutral'">
                  {{ f.folder_group || "未分组" }}
                </span>
              </td>
              <td>
                <select
                  v-if="f.detected_format === 'docx'"
                  :id="'file-view-' + f.project_file_id"
                  :name="'file_view_' + f.project_file_id"
                  v-model="f.selected_view"
                  class="select"
                  aria-label="DOCX 视图"
                  style="min-height: 28px; font-size: 12px; padding: 3px 8px"
                >
                  <option value="accepted">接受后</option>
                  <option value="original">原稿</option>
                </select>
                <input
                  v-else-if="['pdf', 'tif', 'tiff'].indexOf(f.detected_format) !== -1"
                  :id="'file-scope-' + f.project_file_id"
                  :name="'file_scope_' + f.project_file_id"
                  v-model="f.page_scope"
                  class="input tabular"
                  aria-label="页码范围"
                  style="width: 96px; min-height: 28px; font-size: 12px"
                  placeholder="全部页"
                />
                <span v-else class="muted">全量</span>
              </td>
              <td style="text-align: right">
                <button
                  type="button"
                  class="btn icon-only ghost"
                  title="移除文件"
                  aria-label="移除文件"
                  @click="removeFile(f)"
                >
                  <SfIcon name="trash" :size="14" />
                </button>
              </td>
            </tr>
          </tbody>
        </table>
      </div>
    </section>

    <!-- ================================================================
         Bottom Precision Action & Channel Bar
         ================================================================ -->
    <section class="surface launch-bar">
      <div class="launch-top">
        <div class="row" style="gap: 8px">
          <span class="muted" style="font-weight: 500">检查通道</span>
          <button
            v-for="ch in allChannelOptions"
            :key="ch.id"
            type="button"
            class="channel-chip"
            :class="{ active: selectedChannels.indexOf(ch.id) !== -1 }"
            :disabled="!isChannelAvailable(ch.id)"
            :title="channelTooltip(ch.id)"
            @click="toggleChannel(ch.id)"
          >
            <SfIcon
              v-if="selectedChannels.indexOf(ch.id) !== -1"
              name="check"
              :size="12"
            />
            <span>{{ ch.label }}</span>
          </button>
        </div>

        <div class="row" style="gap: 10px">
          <div v-if="needsParser" class="row" style="gap: 6px">
            <label class="muted" for="mineru-tier-select">解析档位</label>
            <select
              id="mineru-tier-select"
              name="mineru_tier"
              v-model="mineruTier"
              class="select"
              style="min-height: 31px; font-size: 12.5px"
              :title="
                vlmAvailable
                  ? 'Standard / Advanced 使用本地离线 1.2B VLM，精度更高但耗时更长'
                  : 'Standard / Advanced 需在模型目录准备本地 MinerU2.5-Pro-2605-1.2B-GGUF 权重'
              "
            >
              <option value="auto">自动（快查 Flash / 找异 Basic）</option>
              <option value="flash">Flash · 极速小模型</option>
              <option value="basic">Basic · 标准小模型</option>
              <option value="standard" :disabled="!availableMineruTiers.has('standard')">
                Standard · 本地 VLM{{ availableMineruTiers.has("standard") ? "" : "（缺权重）" }}
              </option>
              <option value="advanced" :disabled="!availableMineruTiers.has('advanced')">
                Advanced · 深度 VLM{{ availableMineruTiers.has("advanced") ? "" : "（缺权重）" }}
              </option>
            </select>
            <label class="muted" for="smart-upgrade-select" style="margin-left: 4px">智能升档</label>
            <select
              id="smart-upgrade-select"
              name="smart_tier_upgrade"
              v-model="smartTierUpgrade"
              class="select"
              style="min-height: 31px; font-size: 12.5px"
              title="按页面表格/模糊缺口自动升档精查；自动模式在独显且就绪本地 VLM 权重时最高升至 Standard"
            >
              <option value="auto">自动（按硬件）</option>
              <option value="basic">仅表格升档 Basic</option>
              <option value="standard" :disabled="!availableMineruTiers.has('standard')">
                最高 Standard VLM{{ availableMineruTiers.has("standard") ? "" : "（缺权重）" }}
              </option>
              <option value="advanced" :disabled="!availableMineruTiers.has('advanced')">
                最高 Advanced VLM{{ availableMineruTiers.has("advanced") ? "" : "（缺权重）" }}
              </option>
              <option value="off">关闭升档</option>
            </select>
          </div>

          <label class="muted" for="profile-select">预设</label>
          <select
            id="profile-select"
            name="profile_id"
            v-model="profileId"
            class="select"
            style="min-height: 31px; font-size: 12.5px"
            @change="applyProfileChannels"
          >
            <option value="contract_diff">合同严格找异</option>
            <option value="general">通用文档查同</option>
            <option value="bidding">招投标查同</option>
            <option value="academic_report">论文与报告</option>
            <option value="archive_dedup">档案视觉去重</option>
          </select>
        </div>
      </div>

      <div class="launch-bottom">
        <div class="muted">
          <template v-if="inputIssue">{{ inputIssue }}</template>
          <template v-else>
            准备就绪 · 后台异步执行，不阻塞浏览 · 必检范围未完整核实时不会误报“无差异”
          </template>
        </div>

        <div class="row">
          <button
            v-if="workbenchLens === 'folder'"
            type="button"
            class="btn"
            @click="emit('go-pairings')"
          >
            <SfIcon name="folder-tree" :size="14" />
            <span>{{ activePairingVersion ? `查看目录配对 v${activePairingVersion}` : "确认目录配对" }}</span>
          </button>

          <button
            type="button"
            class="btn lg primary"
            :disabled="!canRun"
            @click="launchJob"
          >
            <SfIcon name="play" :size="14" />
            <span>{{ launching ? "正在启动…" : "开始离线比对" }}</span>
          </button>
        </div>
      </div>
    </section>
  </div>
</template>

<style scoped>
.compare-workbench {
  display: flex;
  flex-direction: column;
  gap: 18px;
}

.dual-stage {
  display: grid;
  grid-template-columns: minmax(0, 1fr) 44px minmax(0, 1fr);
  gap: 12px;
  align-items: stretch;
}

.drop-well {
  background: var(--bg-surface);
  border: 1.5px dashed var(--border-strong);
  border-radius: var(--radius-lg);
  padding: 16px 18px;
  min-height: 220px;
  display: flex;
  flex-direction: column;
  justify-content: space-between;
  transition: border-color 160ms var(--ease-apple), background-color 160ms ease, box-shadow 160ms ease, transform 160ms var(--ease-apple);
}

.drop-well.filled {
  border-style: solid;
  border-color: var(--border-hairline);
  box-shadow: var(--shadow-sm);
}

.drop-well.active {
  border-color: var(--accent);
  background: var(--accent-soft);
  transform: translateY(-2px);
}

.slot-header {
  display: flex;
  align-items: center;
  justify-content: space-between;
  min-height: 28px;
}

.drop-empty {
  flex: 1;
  display: flex;
  flex-direction: column;
  align-items: center;
  justify-content: center;
  text-align: center;
  gap: 8px;
  padding: 20px 12px;
  cursor: pointer;
}

.drop-icon {
  width: 46px;
  height: 46px;
  border-radius: 13px;
  background: var(--bg-well-subtle);
  color: var(--ink-secondary);
  display: flex;
  align-items: center;
  justify-content: center;
  margin-bottom: 2px;
}

.drop-icon.accent {
  background: var(--accent-soft);
  color: var(--accent);
}

.drop-headline {
  font-size: 14px;
  font-weight: 600;
  color: var(--ink-primary);
}

.filled-file {
  display: flex;
  align-items: center;
  gap: 14px;
  padding: 18px 4px;
}

.file-glyph {
  width: 52px;
  height: 52px;
  border-radius: 14px;
  background: var(--bg-well-subtle);
  color: var(--ink-secondary);
  display: flex;
  align-items: center;
  justify-content: center;
  flex-shrink: 0;
}

.file-glyph.accent {
  background: var(--accent-soft);
  color: var(--accent);
}

.filled-meta {
  min-width: 0;
  flex: 1;
}

.filled-name {
  font-size: 15px;
  font-weight: 600;
  color: var(--ink-primary);
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
  margin-bottom: 6px;
}

.filled-sub {
  display: flex;
  align-items: center;
  gap: 8px;
  font-size: 12.5px;
  color: var(--ink-tertiary);
}

.slot-controls {
  display: flex;
  align-items: center;
  gap: 8px;
  padding-top: 12px;
  border-top: 1px solid var(--border-subtle);
}

.swap-col {
  display: flex;
  align-items: center;
  justify-content: center;
}

.swap-btn {
  width: 38px;
  height: 38px;
  border-radius: 999px;
  border: 1px solid var(--border-hairline);
  background: var(--bg-surface);
  color: var(--ink-secondary);
  box-shadow: var(--shadow-sm);
  cursor: pointer;
  display: inline-flex;
  align-items: center;
  justify-content: center;
  transition: transform 160ms var(--ease-apple), color 140ms ease, border-color 140ms ease;
}

.swap-btn:hover:not(:disabled) {
  color: var(--accent);
  border-color: var(--accent);
  transform: scale(1.06);
}

.swap-btn:disabled {
  opacity: 0.4;
  cursor: not-allowed;
}

.batch-drop {
  border: 1.5px dashed var(--border-strong);
  border-radius: var(--radius-md);
  background: var(--bg-well-subtle);
  padding: 28px 16px;
  display: flex;
  flex-direction: column;
  align-items: center;
  text-align: center;
  gap: 6px;
  transition: border-color 160ms ease, background-color 160ms ease;
}

.batch-drop.active {
  border-color: var(--accent);
  background: var(--accent-soft);
}

.folder-drop-body {
  flex: 1;
  display: flex;
  flex-direction: column;
  align-items: center;
  justify-content: center;
  gap: 10px;
  padding: 18px 8px;
}

.launch-bar {
  display: flex;
  flex-direction: column;
  gap: 14px;
}

.launch-top {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 12px;
  flex-wrap: wrap;
}

.launch-bottom {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 14px;
  flex-wrap: wrap;
  padding-top: 14px;
  border-top: 1px solid var(--border-subtle);
}

.channel-chip {
  appearance: none;
  border: 1px solid var(--border-hairline);
  background: var(--bg-well-subtle);
  color: var(--ink-secondary);
  padding: 5px 11px;
  border-radius: 999px;
  font-size: 12.5px;
  font-weight: 500;
  cursor: pointer;
  display: inline-flex;
  align-items: center;
  gap: 5px;
  transition: background-color 140ms ease, color 140ms ease, border-color 140ms ease;
}

.channel-chip:hover:not(:disabled) {
  border-color: var(--border-strong);
  color: var(--ink-primary);
}

.channel-chip.active {
  background: var(--accent-soft);
  border-color: rgba(0, 113, 227, 0.3);
  color: var(--accent);
  font-weight: 600;
}

.channel-chip:disabled {
  opacity: 0.42;
  cursor: not-allowed;
}

@media (max-width: 860px) {
  .dual-stage {
    grid-template-columns: minmax(0, 1fr);
  }
  .swap-col {
    height: 36px;
  }
}
</style>
