<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, ref } from "vue";
import { api } from "./api/client";
import CorporaManagerView from "./components/CorporaManagerView.vue";
import DualPaneReviewerView from "./components/DualPaneReviewerView.vue";
import FolderPairingView from "./components/FolderPairingView.vue";
import ResultOverviewView from "./components/ResultOverviewView.vue";
import RuntimeSettingsModal from "./components/RuntimeSettingsModal.vue";
import UploadWizardView from "./components/UploadWizardView.vue";
import JobActivityPill from "./components/ui/JobActivityPill.vue";
import SfIcon from "./components/ui/SfIcon.vue";
import type {
  CapabilitiesResponse,
  CorpusVersionRecord,
  JobStatusRecord,
  MatrixPairItem,
  ProjectFileRecord,
  ProjectRecord,
  ResultSummary,
  ThemePreference,
} from "./types/api";
import { useTheme } from "./utils/theme";

type TabId = "upload" | "pairings" | "overview" | "review" | "corpora";

const { preference: themePref, setTheme } = useTheme();

const activeTab = ref<TabId>("upload");
const isMobileViewport = ref(typeof window !== "undefined" ? window.innerWidth <= 960 : false);
const sidebarOpen = ref(!isMobileViewport.value);
const capabilities = ref<CapabilitiesResponse | null>(null);
const settingsModalOpen = ref(false);
const projects = ref<ProjectRecord[]>([]);
const activeProjectId = ref<string | null>(null);
const showNewProject = ref(false);
const newProjectName = ref("");
const files = ref<ProjectFileRecord[]>([]);
const jobs = ref<JobStatusRecord[]>([]);

const activePairingVersion = ref<number | null>(null);
const activeResultId = ref<string | null>(null);
const summary = ref<ResultSummary | null>(null);
const matrixPairs = ref<MatrixPairItem[]>([]);
const activePair = ref<MatrixPairItem | null>(null);
const frozenCorpusVersions = ref<CorpusVersionRecord[]>([]);
const globalError = ref<string | null>(null);

// Async job polling state
const trackedJob = ref<JobStatusRecord | null>(null);
const trackedStartedAt = ref<number>(0);
const elapsedSeconds = ref<number>(0);
const cancelingJob = ref(false);
let pollTimer: number | null = null;
let elapsedTimer: number | null = null;

const activeProject = computed(
  () => projects.value.find((p) => p.project_id === activeProjectId.value) || null
);

const mineruBadgeLabel = computed(() => {
  const m = capabilities.value?.mineru;
  if (!m) return "";
  if (!m.available) return "纯视觉/原生模式";
  const mode = m.device_mode === "gpu" ? "GPU" : m.device_mode === "cpu" ? "CPU" : "自动加速";
  return m.custom_model_dir ? `MinerU 就绪 · ${mode} · 自定义模型` : `MinerU 就绪 · ${mode}`;
});

async function refreshCapabilities() {
  try {
    capabilities.value = await api.getCapabilities();
  } catch {
    // non-fatal
  }
}

const currentPageTitle = computed(() => {
  switch (activeTab.value) {
    case "upload":
      return "快速比对";
    case "pairings":
      return "目录配对";
    case "overview":
      return "结果概览";
    case "review":
      return activePair.value
        ? `${activePair.value.input_a_name || activePair.value.input_a_id} ↔ ${
            activePair.value.input_b_name || activePair.value.input_b_id
          }`
        : "双栏审阅";
    case "corpora":
      return "常驻历史库";
    default:
      return "VeriDiff";
  }
});

function stopPolling() {
  if (pollTimer !== null) {
    window.clearTimeout(pollTimer);
    pollTimer = null;
  }
  if (elapsedTimer !== null) {
    window.clearInterval(elapsedTimer);
    elapsedTimer = null;
  }
}

async function bootstrap() {
  globalError.value = null;
  try {
    const [caps, projList] = await Promise.all([api.getCapabilities(), api.listProjects()]);
    capabilities.value = caps;
    projects.value = projList.projects;
    if (projects.value.length > 0 && !activeProjectId.value) {
      activeProjectId.value = projects.value[0].project_id;
      await refreshProjectState();
    }
    void refreshAllFrozenCorpora();
  } catch (err) {
    globalError.value = err instanceof Error ? err.message : String(err);
  }
}

async function refreshAllFrozenCorpora() {
  try {
    const res = await api.listCorpora();
    const frozen: CorpusVersionRecord[] = [];
    for (let i = 0; i < res.corpora.length; i += 1) {
      try {
        const vers = await api.listCorpusVersions(res.corpora[i].corpus_id);
        for (let j = 0; j < vers.versions.length; j += 1) {
          if (vers.versions[j].status === "FROZEN") frozen.push(vers.versions[j]);
        }
      } catch {
        // ignore inaccessible corpus
      }
    }
    frozenCorpusVersions.value = frozen;
  } catch {
    // non-fatal
  }
}

async function ensureProject(): Promise<string> {
  if (activeProjectId.value) return activeProjectId.value;
  const stamp = new Date();
  const label = `比对工作区 ${stamp.getMonth() + 1}-${stamp.getDate()} ${String(
    stamp.getHours()
  ).padStart(2, "0")}:${String(stamp.getMinutes()).padStart(2, "0")}`;
  const created = await api.createProject(label);
  projects.value = [created, ...projects.value];
  activeProjectId.value = created.project_id;
  await refreshProjectState();
  return created.project_id;
}

async function createProject() {
  const name = newProjectName.value.trim() || "本地离线核查工作区";
  globalError.value = null;
  try {
    const created = await api.createProject(name);
    newProjectName.value = "";
    showNewProject.value = false;
    projects.value = [created, ...projects.value];
    activeProjectId.value = created.project_id;
    resetResultView();
    await refreshProjectState();
  } catch (err) {
    globalError.value = err instanceof Error ? err.message : String(err);
  }
}

function resetResultView() {
  activePairingVersion.value = null;
  activeResultId.value = null;
  summary.value = null;
  matrixPairs.value = [];
  activePair.value = null;
}

async function refreshFiles() {
  if (!activeProjectId.value) {
    files.value = [];
    return;
  }
  const res = await api.listProjectFiles(activeProjectId.value);
  files.value = res.files.map((f) => ({
    ...f,
    selected_view: f.selected_view || "accepted",
  }));
}

async function refreshJobs() {
  if (!activeProjectId.value) {
    jobs.value = [];
    return;
  }
  try {
    const res = await api.listJobs(activeProjectId.value, 30);
    jobs.value = res.jobs;
  } catch {
    jobs.value = [];
  }
}

async function refreshProjectState() {
  await Promise.all([refreshFiles(), refreshJobs()]);
}

async function onProjectChanged() {
  stopPolling();
  trackedJob.value = null;
  resetResultView();
  await refreshProjectState();
}

async function openResult(resultId: string, preferredTab: TabId = "overview") {
  if (!activeProjectId.value) return;
  globalError.value = null;
  try {
    // Switch away and clear stale pair first so Reviewer never requests old inputIds under the new resultId
    activePair.value = null;
    activeTab.value = preferredTab;
    const [sum, mat] = await Promise.all([
      api.getResultSummary(activeProjectId.value, resultId),
      api.getResultMatrix(activeProjectId.value, resultId),
    ]);
    activeResultId.value = resultId;
    summary.value = sum;
    matrixPairs.value = mat.pairs;
    activePair.value = mat.pairs[0] || null;
    if (isMobileViewport.value) sidebarOpen.value = false;
  } catch (err) {
    globalError.value = err instanceof Error ? err.message : String(err);
  }
}

function selectTab(tab: TabId) {
  activeTab.value = tab;
  if (isMobileViewport.value) sidebarOpen.value = false;
}

function onViewportResize() {
  const narrow = window.innerWidth <= 960;
  if (narrow !== isMobileViewport.value) {
    isMobileViewport.value = narrow;
    sidebarOpen.value = !narrow;
  }
}

function onGlobalKeyDown(e: KeyboardEvent) {
  if (e.key === "Escape" && isMobileViewport.value && sidebarOpen.value) {
    sidebarOpen.value = false;
  }
}

function startJobPolling(projectId: string, jobId: string) {
  stopPolling();
  trackedStartedAt.value = Date.now();
  elapsedSeconds.value = 0;
  elapsedTimer = window.setInterval(() => {
    elapsedSeconds.value = (Date.now() - trackedStartedAt.value) / 1000;
  }, 500);

  const tick = async () => {
    try {
      const st = await api.getJob(projectId, jobId);
      if (projectId !== activeProjectId.value) {
        stopPolling();
        return;
      }
      trackedJob.value = st;
      if (st.status === "QUEUED" || st.status === "RUNNING" || st.status === "CANCELING") {
        pollTimer = window.setTimeout(() => {
          void tick();
        }, 550);
        return;
      }
      stopPolling();
      await refreshJobs();
      if (st.status === "SUCCEEDED" && st.result_id) {
        await openResult(st.result_id, "overview");
      }
    } catch (err) {
      stopPolling();
      globalError.value = err instanceof Error ? err.message : String(err);
    }
  };
  void tick();
}

function onJobLaunched(payload: { jobId: string; status: string; resultId: string | null }) {
  if (!activeProjectId.value) return;
  if (payload.status === "SUCCEEDED" && payload.resultId) {
    void refreshJobs();
    void openResult(payload.resultId, "overview");
    return;
  }
  trackedJob.value = {
    job_id: payload.jobId,
    compare_mode: "pair_diff",
    profile_id: "",
    status: "QUEUED",
    stage: "INVENTORY",
    run_epoch: 1,
    result_id: null,
    coverage: null,
    outcome: null,
    completed_units: 0,
    total_inputs: files.value.length,
    created_at: new Date().toISOString(),
  };
  startJobPolling(activeProjectId.value, payload.jobId);
}

async function onCancelTrackedJob() {
  if (!activeProjectId.value || !trackedJob.value) return;
  cancelingJob.value = true;
  try {
    await api.cancelJob(activeProjectId.value, trackedJob.value.job_id);
  } catch (err) {
    globalError.value = err instanceof Error ? err.message : String(err);
  } finally {
    cancelingJob.value = false;
  }
}

async function onResumeTrackedJob() {
  if (!activeProjectId.value || !trackedJob.value) return;
  try {
    await api.resumeJob(activeProjectId.value, trackedJob.value.job_id, false);
    startJobPolling(activeProjectId.value, trackedJob.value.job_id);
  } catch (err) {
    globalError.value = err instanceof Error ? err.message : String(err);
  }
}

function onInspectPair(pair: MatrixPairItem) {
  activePair.value = pair;
  activeTab.value = "review";
}

function modeShortLabel(mode: string): string {
  switch (mode) {
    case "pair_diff":
      return "1v1";
    case "all_to_all":
      return "NvN";
    case "one_to_many":
      return "1vN";
    case "folder_pair_diff":
      return "目录";
    case "corpus_search":
      return "历史库";
    default:
      return mode;
  }
}

function jobDisplayTitle(j: JobStatusRecord): string {
  const names = j.input_names || [];
  if (names.length === 2) return `${names[0]} ↔ ${names[1]}`;
  if (names.length > 2) return `${names[0]} 等 ${j.total_inputs} 份`;
  if (names.length === 1) return names[0];
  return j.job_id.slice(0, 12);
}

function formatShortTime(iso: string): string {
  if (!iso) return "";
  try {
    const d = new Date(iso);
    const mm = String(d.getMonth() + 1).padStart(2, "0");
    const dd = String(d.getDate()).padStart(2, "0");
    const hh = String(d.getHours()).padStart(2, "0");
    const mi = String(d.getMinutes()).padStart(2, "0");
    return `${mm}-${dd} ${hh}:${mi}`;
  } catch {
    return "";
  }
}

const themeChoices: Array<{ value: ThemePreference; icon: "monitor" | "sun" | "moon"; label: string }> = [
  { value: "system", icon: "monitor", label: "跟随系统" },
  { value: "light", icon: "sun", label: "浅色模式" },
  { value: "dark", icon: "moon", label: "深色模式" },
];

onMounted(() => {
  void bootstrap();
  window.addEventListener("resize", onViewportResize);
  window.addEventListener("keydown", onGlobalKeyDown);
});
onBeforeUnmount(() => {
  stopPolling();
  window.removeEventListener("resize", onViewportResize);
  window.removeEventListener("keydown", onGlobalKeyDown);
});
</script>

<template>
  <div style="display: flex; flex-direction: column; height: 100vh; overflow: hidden">
    <div v-if="capabilities && capabilities.insecure_lan_http" class="insecure-banner">
      <SfIcon name="alert" :size="15" />
      <span>
        安全提示：当前处于未加密局域网 HTTP 模式，仅限物理隔离内网使用，建议运行
        tools/gen_lan_cert.sh 部署离线证书。
      </span>
    </div>

    <div class="mac-window" style="flex: 1; min-height: 0">
      <div
        v-if="isMobileViewport && sidebarOpen"
        class="sidebar-backdrop"
        aria-hidden="true"
        @click="sidebarOpen = false"
      />

      <!-- Translucent macOS Sidebar -->
      <aside class="mac-sidebar" :class="{ collapsed: !sidebarOpen }" aria-label="主导航">
        <div class="sidebar-brand">
          <div class="brand-logo" aria-hidden="true">
            <SfIcon name="compare" :size="16" />
          </div>
          <div class="brand-copy" style="flex: 1; min-width: 0">
            <div class="brand-name">VeriDiff</div>
            <div class="brand-caption">离线比对与核查工作台</div>
          </div>
          <button
            v-if="isMobileViewport"
            type="button"
            class="btn icon-only ghost"
            aria-label="关闭导航栏"
            @click="sidebarOpen = false"
          >
            <SfIcon name="x" :size="15" />
          </button>
        </div>

        <!-- Project Selector -->
        <div class="sidebar-project">
          <div class="project-row">
            <select
              id="sidebar-project-select"
              name="active_project"
              v-model="activeProjectId"
              class="select project-select"
              aria-label="当前工作区"
              @change="onProjectChanged"
            >
              <option :value="null">选择工作区…</option>
              <option v-for="p in projects" :key="p.project_id" :value="p.project_id">
                {{ p.name }}
              </option>
            </select>
            <button
              type="button"
              class="btn icon-only ghost"
              title="新建工作区"
              aria-label="新建工作区"
              @click="showNewProject = !showNewProject"
            >
              <SfIcon name="plus" :size="15" />
            </button>
          </div>
          <div v-if="showNewProject" class="project-create-box">
            <input
              id="sidebar-new-project-name"
              name="new_project_name"
              v-model="newProjectName"
              class="input"
              placeholder="输入新工作区名称"
              style="width: 100%; min-height: 30px; font-size: 12.5px"
              @keyup.enter="createProject"
            />
            <div class="row" style="justify-content: flex-end; gap: 6px">
              <button type="button" class="btn sm ghost" @click="showNewProject = false">取消</button>
              <button type="button" class="btn sm primary" @click="createProject">创建</button>
            </div>
          </div>
        </div>

        <nav class="sidebar-scroll">
          <div class="nav-group">
            <div class="nav-group-label">工作台</div>
            <button
              type="button"
              class="nav-item"
              :class="{ active: activeTab === 'upload' }"
              @click="selectTab('upload')"
            >
              <SfIcon name="compare" :size="15" />
              <span class="nav-label">快速比对</span>
              <span v-if="files.length" class="nav-count tabular">{{ files.length }}</span>
            </button>
            <button
              type="button"
              class="nav-item"
              :class="{ active: activeTab === 'pairings' }"
              @click="selectTab('pairings')"
            >
              <SfIcon name="folder-tree" :size="15" />
              <span class="nav-label">目录配对</span>
              <span v-if="activePairingVersion" class="nav-count tabular">
                v{{ activePairingVersion }}
              </span>
            </button>
          </div>

          <div class="nav-group">
            <div class="nav-group-label">分析与审阅</div>
            <button
              type="button"
              class="nav-item"
              :class="{ active: activeTab === 'overview' }"
              @click="selectTab('overview')"
            >
              <SfIcon name="grid" :size="15" />
              <span class="nav-label">结果概览与矩阵</span>
              <span v-if="matrixPairs.length" class="nav-count tabular">
                {{ matrixPairs.length }}
              </span>
            </button>
            <button
              type="button"
              class="nav-item"
              :class="{ active: activeTab === 'review' }"
              @click="selectTab('review')"
            >
              <SfIcon name="split" :size="15" />
              <span class="nav-label">双栏审阅与暗房</span>
              <span v-if="summary && summary.gaps.length" class="nav-count warn tabular">
                {{ summary.gaps.length }}
              </span>
            </button>
          </div>

          <div class="nav-group">
            <div class="nav-group-label">资产库</div>
            <button
              type="button"
              class="nav-item"
              :class="{ active: activeTab === 'corpora' }"
              @click="selectTab('corpora')"
            >
              <SfIcon name="library" :size="15" />
              <span class="nav-label">常驻历史库</span>
              <span v-if="frozenCorpusVersions.length" class="nav-count tabular">
                {{ frozenCorpusVersions.length }}
              </span>
            </button>
          </div>

          <!-- Recent History Runs -->
          <div class="nav-group history-group">
            <div class="nav-group-label">
              <span>最近比对记录</span>
              <span v-if="jobs.length" class="tabular">{{ jobs.length }}</span>
            </div>
            <div v-if="!jobs.length" class="history-empty">暂无历史运行记录</div>
            <button
              v-for="j in jobs.slice(0, 12)"
              :key="j.job_id"
              type="button"
              class="history-item"
              :class="{ active: j.result_id && j.result_id === activeResultId }"
              :disabled="!j.result_id && j.status !== 'RUNNING' && j.status !== 'QUEUED'"
              @click="
                j.result_id
                  ? openResult(j.result_id, 'overview')
                  : startJobPolling(activeProjectId!, j.job_id)
              "
            >
              <span class="history-dot" :class="j.status.toLowerCase()" />
              <div class="history-copy">
                <div class="history-title" :title="jobDisplayTitle(j)">
                  {{ jobDisplayTitle(j) }}
                </div>
                <div class="history-sub tabular">
                  {{ modeShortLabel(j.compare_mode) }} · {{ formatShortTime(j.created_at) }}
                </div>
              </div>
            </button>
          </div>
        </nav>

        <!-- Sidebar Footer: Offline Status + Theme Switcher -->
        <div class="sidebar-footer">
          <div class="offline-meta tabular">
            <span class="offline-dot" />
            <span>
              {{ capabilities ? `v${capabilities.app_version} · 离线` : "正在连接…" }}
            </span>
          </div>
          <div class="theme-switch" role="group" aria-label="外观主题">
            <button
              v-for="t in themeChoices"
              :key="t.value"
              type="button"
              class="theme-btn"
              :class="{ active: themePref === t.value }"
              :title="t.label"
              :aria-label="t.label"
              @click="setTheme(t.value)"
            >
              <SfIcon :name="t.icon" :size="13" />
            </button>
          </div>
        </div>
      </aside>

      <!-- Main Window Surface -->
      <div class="mac-main">
        <header class="mac-titlebar">
          <div class="row-nowrap" style="min-width: 0">
            <button
              type="button"
              class="btn icon-only ghost"
              :title="sidebarOpen ? '收起侧边栏' : '展开侧边栏'"
              aria-label="切换侧边栏"
              @click="sidebarOpen = !sidebarOpen"
            >
              <SfIcon name="sidebar" :size="16" />
            </button>

            <div class="breadcrumb">
              <span class="breadcrumb-root">{{ activeProject?.name || "未选择工作区" }}</span>
              <SfIcon name="chevron-right" :size="12" class="breadcrumb-sep" />
              <span class="breadcrumb-cur">{{ currentPageTitle }}</span>
            </div>
          </div>

          <div class="row-nowrap">
            <button
              v-if="capabilities && capabilities.mineru"
              type="button"
              class="pill neutral"
              style="cursor: pointer; border: 1px solid var(--line-subtle)"
              title="点击配置自定义模型路径与硬件加速"
              @click="settingsModalOpen = true"
            >
              <SfIcon name="sliders" :size="12" />
              <span>{{ mineruBadgeLabel }}</span>
            </button>
            <button
              v-if="activeTab !== 'upload'"
              type="button"
              class="btn sm tinted"
              @click="activeTab = 'upload'"
            >
              <SfIcon name="plus" :size="13" />
              <span>新建比对</span>
            </button>
          </div>
        </header>

        <main class="mac-stage" :class="{ 'full-bleed': activeTab === 'review' }">
          <div class="stage-container" :class="{ wide: activeTab === 'review' }">
            <div v-if="globalError" class="banner error" role="alert">
              <SfIcon name="alert" :size="16" />
              <span style="flex: 1">{{ globalError }}</span>
              <button type="button" class="btn sm ghost" @click="globalError = null">关闭</button>
            </div>

            <UploadWizardView
              v-if="activeTab === 'upload'"
              :project-id="activeProjectId"
              :files="files"
              :capabilities="capabilities"
              :active-pairing-version="activePairingVersion"
              :frozen-corpus-versions="frozenCorpusVersions"
              :ensure-project="ensureProject"
              @files-updated="refreshFiles"
              @job-launched="onJobLaunched"
              @go-pairings="activeTab = 'pairings'"
            />

            <FolderPairingView
              v-else-if="activeTab === 'pairings'"
              :project-id="activeProjectId"
              @pairing-confirmed="
                (ver) => {
                  activePairingVersion = ver;
                }
              "
              @back-to-compare="activeTab = 'upload'"
            />

            <ResultOverviewView
              v-else-if="activeTab === 'overview'"
              :key="summary?.result_id || 'empty'"
              :project-id="activeProjectId"
              :summary="summary"
              :pairs="matrixPairs"
              @inspect-pair="onInspectPair"
              @go-compare="activeTab = 'upload'"
            />

            <DualPaneReviewerView
              v-else-if="activeTab === 'review' && activeProjectId && activeResultId"
              :project-id="activeProjectId"
              :result-id="activeResultId"
              :pair="activePair"
              :summary="summary"
              @back-overview="activeTab = 'overview'"
            />

            <section v-else-if="activeTab === 'review'" class="surface empty-state">
              <div class="empty-icon-wrap">
                <SfIcon name="split" :size="24" />
              </div>
              <h2 class="empty-title">尚未选择待审阅的文档对</h2>
              <p class="empty-desc">
                完成一次比对任务，或在左侧「最近比对记录」中选择历史结果，即可进入双栏全文对照与视觉暗房。
              </p>
              <button type="button" class="btn primary" @click="activeTab = 'upload'">
                前往快速比对
              </button>
            </section>

            <CorporaManagerView
              v-else-if="activeTab === 'corpora'"
              :project-id="activeProjectId"
              :project-files="files"
              @versions-updated="(vers) => (frozenCorpusVersions = vers)"
            />
          </div>
        </main>

        <JobActivityPill
          :job="trackedJob"
          :elapsed-seconds="elapsedSeconds"
          :canceling="cancelingJob"
          @cancel="onCancelTrackedJob"
          @resume="onResumeTrackedJob"
          @open-result="(rid) => openResult(rid, 'overview')"
          @dismiss="trackedJob = null"
        />

        <RuntimeSettingsModal
          :open="settingsModalOpen"
          @close="settingsModalOpen = false"
          @saved="() => void refreshCapabilities()"
        />
      </div>
    </div>
  </div>
</template>

<style scoped>
.sidebar-brand {
  display: flex;
  align-items: center;
  gap: 10px;
  padding: 16px 14px 12px;
}

.brand-logo {
  width: 30px;
  height: 30px;
  border-radius: 8px;
  background: var(--accent);
  color: #ffffff;
  display: flex;
  align-items: center;
  justify-content: center;
  box-shadow: 0 2px 6px rgba(0, 113, 227, 0.28);
  flex-shrink: 0;
}

.brand-name {
  font-family: var(--font-display);
  font-size: 15px;
  font-weight: 700;
  letter-spacing: -0.02em;
  color: var(--ink-primary);
  line-height: 1.2;
}

.brand-caption {
  font-size: 11px;
  color: var(--ink-tertiary);
}

.sidebar-project {
  padding: 0 12px 12px;
  border-bottom: 1px solid var(--border-subtle);
}

.project-row {
  display: flex;
  align-items: center;
  gap: 6px;
}

.project-select {
  flex: 1;
  min-width: 0;
  min-height: 31px;
  padding: 4px 24px 4px 8px;
  font-size: 12.5px;
  font-weight: 500;
  text-overflow: ellipsis;
  overflow: hidden;
  white-space: nowrap;
}

.sidebar-backdrop {
  position: fixed;
  top: 0;
  right: 0;
  bottom: 0;
  left: 0;
  background: rgba(0, 0, 0, 0.36);
  z-index: 50;
}

.project-create-box {
  margin-top: 8px;
  display: flex;
  flex-direction: column;
  gap: 6px;
}

.sidebar-scroll {
  flex: 1;
  min-height: 0;
  overflow-y: auto;
  padding: 10px 10px 16px;
  display: flex;
  flex-direction: column;
  gap: 16px;
}

.nav-group {
  display: flex;
  flex-direction: column;
  gap: 2px;
}

.nav-group-label {
  font-size: 11px;
  font-weight: 600;
  color: var(--ink-tertiary);
  padding: 2px 10px 4px;
  display: flex;
  align-items: center;
  justify-content: space-between;
}

.nav-item {
  appearance: none;
  border: none;
  background: transparent;
  color: var(--ink-secondary);
  padding: 7px 10px;
  border-radius: 8px;
  font-size: 13px;
  font-weight: 500;
  text-align: left;
  cursor: pointer;
  display: flex;
  align-items: center;
  gap: 9px;
  transition: background-color 120ms ease, color 120ms ease;
}

.nav-item:hover {
  background: var(--bg-well);
  color: var(--ink-primary);
}

.nav-item.active {
  background: var(--accent-soft);
  color: var(--accent);
  font-weight: 600;
}

.nav-label {
  flex: 1;
  min-width: 0;
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
}

.nav-count {
  font-size: 11px;
  padding: 1px 6px;
  border-radius: 999px;
  background: var(--bg-well);
  color: var(--ink-tertiary);
}

.nav-item.active .nav-count {
  background: var(--accent);
  color: #ffffff;
}

.nav-count.warn {
  background: var(--gap-bg);
  color: var(--gap-ink);
}

.history-empty {
  padding: 6px 10px;
  font-size: 12px;
  color: var(--ink-tertiary);
}

.history-item {
  appearance: none;
  border: none;
  background: transparent;
  width: 100%;
  text-align: left;
  padding: 7px 10px;
  border-radius: 8px;
  cursor: pointer;
  display: flex;
  align-items: flex-start;
  gap: 8px;
  transition: background-color 120ms ease;
}

.history-item:hover:not(:disabled) {
  background: var(--bg-well);
}

.history-item.active {
  background: var(--accent-soft);
}

.history-item:disabled {
  opacity: 0.5;
  cursor: default;
}

.history-dot {
  width: 7px;
  height: 7px;
  border-radius: 999px;
  margin-top: 5px;
  flex-shrink: 0;
  background: var(--ink-tertiary);
}

.history-dot.succeeded {
  background: var(--diff-add-ink);
}

.history-dot.running,
.history-dot.queued {
  background: var(--accent);
}

.history-dot.failed {
  background: var(--diff-del-ink);
}

.history-copy {
  flex: 1;
  min-width: 0;
}

.history-title {
  font-size: 12.5px;
  font-weight: 500;
  color: var(--ink-primary);
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
}

.history-sub {
  font-size: 11px;
  color: var(--ink-tertiary);
}

.sidebar-footer {
  padding: 10px 12px;
  border-top: 1px solid var(--border-subtle);
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
}

.offline-meta {
  display: flex;
  align-items: center;
  gap: 6px;
  font-size: 11.5px;
  color: var(--ink-tertiary);
}

.offline-dot {
  width: 7px;
  height: 7px;
  border-radius: 999px;
  background: var(--diff-add-ink);
}

.theme-switch {
  display: inline-flex;
  align-items: center;
  padding: 2px;
  border-radius: 7px;
  background: var(--bg-well);
  gap: 1px;
}

.theme-btn {
  appearance: none;
  border: none;
  background: transparent;
  color: var(--ink-tertiary);
  width: 24px;
  height: 22px;
  border-radius: 5px;
  cursor: pointer;
  display: inline-flex;
  align-items: center;
  justify-content: center;
  transition: background-color 140ms ease, color 140ms ease;
}

.theme-btn.active {
  background: var(--bg-surface);
  color: var(--ink-primary);
  box-shadow: var(--shadow-segment);
}

.breadcrumb {
  display: flex;
  align-items: center;
  gap: 6px;
  min-width: 0;
  font-size: 13.5px;
}

.breadcrumb-root {
  color: var(--ink-tertiary);
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
  max-width: 180px;
}

.breadcrumb-sep {
  color: var(--ink-tertiary);
  opacity: 0.65;
}

.breadcrumb-cur {
  font-weight: 600;
  color: var(--ink-primary);
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
  max-width: 480px;
}
</style>
