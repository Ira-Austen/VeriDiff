<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, ref, watch } from "vue";
import { api } from "../api/client";
import type {
  DeviceMode,
  RuntimeSettingsData,
  RuntimeSettingsResponse,
  SmallBackend,
} from "../types/api";
import SfIcon from "./ui/SfIcon.vue";

const props = defineProps<{
  open: boolean;
}>();

const emit = defineEmits<{
  (e: "close"): void;
  (e: "saved", data: RuntimeSettingsResponse): void;
}>();

const loading = ref(false);
const probing = ref(false);
const saving = ref(false);
const showAdvanced = ref(false);
const errorMsg = ref<string | null>(null);
const statusNote = ref<string | null>(null);
const snapshot = ref<RuntimeSettingsResponse | null>(null);
const probeResult = ref<RuntimeSettingsResponse | null>(null);

const form = ref<RuntimeSettingsData>({
  models_root: null,
  mineru_model_dir: null,
  mineru_home_dir: null,
  mineru_env_dir: null,
  verify_manifest: true,
  device_mode: "auto",
  small_backend: "auto",
  intra_op_threads: 0,
  inter_op_threads: 1,
  worker_idle_timeout_sec: 300,
});

const deviceOptions: { value: DeviceMode; label: string; hint: string }[] = [
  { value: "auto", label: "自动（推荐）", hint: "复用 MinerU 原生检测与集显校准，独显直通/无加速回退 CPU" },
  { value: "cpu", label: "仅 CPU", hint: "强制使用 CPU 推理，按有效核数自适应或自定义线程" },
  { value: "gpu", label: "强制 GPU", hint: "强制路由 DirectML / WebGPU / PyTorch GPU，不可用时回退 CPU" },
];

const backendOptions: { value: SmallBackend; label: string }[] = [
  { value: "auto", label: "自动" },
  { value: "onnx", label: "ONNX" },
  { value: "torch", label: "PyTorch" },
];

const lockedSet = computed(() => new Set(snapshot.value?.locked_fields || []));
const isWritable = computed(() => snapshot.value?.writable ?? false);
const activeView = computed(() => probeResult.value || snapshot.value);

function isLocked(field: keyof RuntimeSettingsData): boolean {
  return !isWritable.value || lockedSet.value.has(field);
}

function sourceLabel(field: keyof RuntimeSettingsData): string {
  const src = snapshot.value?.sources?.[field];
  if (src === "env") return "环境变量锁定";
  if (src === "runtime") return "运行时设置";
  if (src === "config") return "配置文件";
  return "默认";
}

function formatMemoryGb(bytes?: number | null): string {
  if (!bytes || bytes <= 0) return "未知显存";
  return `${(bytes / 1024 ** 3).toFixed(1)} GB`;
}

function gpuKindLabel(kind?: string, uma?: boolean | null): string {
  if (kind === "discrete" || uma === false) return "独显";
  if (kind === "integrated" || uma === true) return "集显";
  return "未知类型";
}

function buildPatch(): Partial<RuntimeSettingsData> {
  const patch: Partial<RuntimeSettingsData> = {};
  const keys = Object.keys(form.value) as (keyof RuntimeSettingsData)[];
  for (const key of keys) {
    if (!lockedSet.value.has(key)) {
      (patch as Record<string, unknown>)[key] = form.value[key];
    }
  }
  return patch;
}

function applySnapshot(res: RuntimeSettingsResponse) {
  snapshot.value = res;
  form.value = { ...res.settings };
}

async function loadSettings() {
  loading.value = true;
  errorMsg.value = null;
  statusNote.value = null;
  probeResult.value = null;
  try {
    const res = await api.getRuntimeSettings(true);
    applySnapshot(res);
  } catch (err) {
    errorMsg.value = err instanceof Error ? err.message : String(err);
  } finally {
    loading.value = false;
  }
}

async function runProbe() {
  if (probing.value || saving.value) return;
  probing.value = true;
  errorMsg.value = null;
  statusNote.value = null;
  try {
    const res = await api.probeRuntimeSettings(buildPatch());
    probeResult.value = res;
    if (res.mineru.available) {
      statusNote.value = `试检通过：已识别本地模型目录 ${res.paths.mineru_model_base_dir}`;
    } else {
      errorMsg.value = `试检未通过：${res.mineru.reason || "模型路径或环境无效"}`;
    }
  } catch (err) {
    errorMsg.value = err instanceof Error ? err.message : String(err);
  } finally {
    probing.value = false;
  }
}

async function saveSettings() {
  if (saving.value || !isWritable.value) return;
  saving.value = true;
  errorMsg.value = null;
  statusNote.value = null;
  try {
    const res = await api.updateRuntimeSettings(buildPatch());
    applySnapshot(res);
    probeResult.value = null;
    statusNote.value = res.mineru.available
      ? "设置已保存并热生效（旧解析进程已回收）。"
      : `设置已保存，但当前 MinerU 校验未通过：${res.mineru.reason || "请检查模型目录"}`;
    emit("saved", res);
  } catch (err) {
    errorMsg.value = err instanceof Error ? err.message : String(err);
  } finally {
    saving.value = false;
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
      void loadSettings();
    }
  }
);

onMounted(() => window.addEventListener("keydown", onKeyDown));
onBeforeUnmount(() => window.removeEventListener("keydown", onKeyDown));
</script>

<template>
  <Teleport to="body">
    <div
      v-if="open"
      class="settings-backdrop"
      role="dialog"
      aria-modal="true"
      aria-labelledby="runtime-settings-title"
      @click="emit('close')"
    >
      <div class="settings-sheet surface" @click.stop>
        <header class="settings-head">
          <div>
            <h2 id="runtime-settings-title" class="settings-title">模型路径与硬件加速设置</h2>
            <p class="settings-sub">
              完全离线运行，直接复用 MinerU 4.4.6 原生硬件检测、集显校准与多后端路由。
            </p>
          </div>
          <button
            type="button"
            class="btn sm ghost icon-only"
            aria-label="关闭设置窗口"
            @click="emit('close')"
          >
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
        <div v-if="snapshot && !snapshot.writable" class="banner warning">
          <SfIcon name="lock" :size="15" />
          <span>当前为局域网只读视图，仅管理员或本机模式可修改模型路径与硬件配置。</span>
        </div>

        <div v-if="loading && !snapshot" class="muted" style="padding: 20px 0; font-size: 13px">
          正在读取本地硬件与模型状态…
        </div>

        <template v-else-if="snapshot">
          <!-- Hardware Inventory Card -->
          <section class="panel-box">
            <div class="panel-head">
              <span class="panel-title">
                <SfIcon name="monitor" :size="14" />
                <span>本机硬件与 MinerU 状态</span>
              </span>
              <span class="pill" :class="activeView?.mineru.available ? 'add' : 'mod'">
                {{ activeView?.mineru.available ? "MinerU 就绪" : "MinerU 未就绪" }}
              </span>
            </div>

            <div class="hw-grid tabular">
              <div class="hw-item">
                <span class="hw-label">有效 CPU 核数</span>
                <span class="hw-val">
                  {{ activeView?.mineru.hardware?.cpu_count ?? activeView?.effective_cpu_count }} 核
                  （生效线程 {{ activeView?.effective_threads.intra_op_threads }}/{{
                    activeView?.effective_threads.inter_op_threads
                  }}）
                </span>
              </div>
              <div class="hw-item">
                <span class="hw-label">ONNX Providers</span>
                <span class="hw-val">
                  {{
                    activeView?.mineru.hardware?.onnx?.providers?.length
                      ? activeView.mineru.hardware.onnx.providers.join(", ")
                      : "未探测"
                  }}
                </span>
              </div>
              <div class="hw-item">
                <span class="hw-label">检测到的 GPU</span>
                <span class="hw-val">
                  <template v-if="activeView?.mineru.hardware?.gpus?.length">
                    <span
                      v-for="(gpu, idx) in activeView.mineru.hardware.gpus"
                      :key="`${gpu.name}-${idx}`"
                      class="gpu-chip"
                    >
                      {{ gpu.name }}（{{ gpuKindLabel(gpu.kind, gpu.unified_memory) }} ·
                      {{ formatMemoryGb(gpu.dedicated_memory_bytes) }}）
                    </span>
                  </template>
                  <template v-else>未发现可用 GPU（使用 CPU 路径）</template>
                </span>
              </div>
              <div class="hw-item">
                <span class="hw-label">MinerU 选型与校准</span>
                <span class="hw-val">
                  {{ activeView?.mineru.hardware?.onnx?.selected_device?.reason || "—" }}
                  <template v-if="activeView?.mineru.hardware?.calibration?.ratio">
                    · 集显耗时比
                    {{ (activeView.mineru.hardware.calibration.ratio * 100).toFixed(1) }}%
                  </template>
                </span>
              </div>
              <div class="hw-item">
                <span class="hw-label">当前已就绪解析档位</span>
                <span class="hw-val">
                  {{
                    ((activeView?.mineru.runtime?.available_tiers as string[] | undefined) || []).length
                      ? (activeView?.mineru.runtime?.available_tiers as string[]).join(" / ")
                      : "未就绪"
                  }}
                </span>
              </div>
              <div class="hw-item">
                <span class="hw-label">本地 VLM（Standard / Advanced）</span>
                <span class="hw-val">
                  <template v-if="activeView?.mineru.runtime?.vlm_available">
                    已就绪（{{
                      ((activeView?.mineru.runtime?.vlm_engines as string[] | undefined) || []).join(
                        ", "
                      )
                    }}）
                  </template>
                  <template v-else>
                    未安装权重（可选：下载 MinerU2.5-Pro-2605-1.2B-GGUF 至模型目录）
                  </template>
                </span>
              </div>
            </div>
            <div v-if="activeView && !activeView.mineru.available && activeView.mineru.reason" class="hw-warn">
              {{ activeView.mineru.reason }}
            </div>
          </section>

          <!-- Model Paths Section -->
          <section class="panel-box">
            <div class="panel-head">
              <span class="panel-title">
                <SfIcon name="folder" :size="14" />
                <span>模型文件路径</span>
              </span>
              <span class="muted" style="font-size: 11px">
                支持指向父目录或直接指向 MinerU-4_models_onnx / torch 目录
              </span>
            </div>

            <div class="field-group">
              <label for="rt-mineru-model-dir" class="field-label">
                <span>自定义 MinerU 模型目录</span>
                <span class="src-tag">{{ sourceLabel("mineru_model_dir") }}</span>
              </label>
              <input
                id="rt-mineru-model-dir"
                v-model="form.mineru_model_dir"
                type="text"
                class="input mono"
                :disabled="isLocked('mineru_model_dir')"
                placeholder="留空则使用默认 ./models/mineru"
              />
              <div class="field-hint mono">
                当前生效：{{ activeView?.paths.mineru_model_base_dir }}
              </div>
            </div>

            <div class="field-group">
              <label for="rt-models-root" class="field-label">
                <span>可选扩展模型目录（语义 / 版面）</span>
                <span class="src-tag">{{ sourceLabel("models_root") }}</span>
              </label>
              <input
                id="rt-models-root"
                v-model="form.models_root"
                type="text"
                class="input mono"
                :disabled="isLocked('models_root')"
                placeholder="留空则使用默认 ./models"
              />
              <div class="field-hint mono">当前生效：{{ activeView?.paths.models_root }}</div>
            </div>

            <label class="check-row" for="rt-verify-manifest">
              <input
                id="rt-verify-manifest"
                v-model="form.verify_manifest"
                type="checkbox"
                :disabled="isLocked('verify_manifest')"
              />
              <span>严格校验 ONNX 模型清单 SHA-256（推荐；自备微调模型可关闭，仍检查文件完整性）</span>
            </label>

            <button type="button" class="btn sm ghost" @click="showAdvanced = !showAdvanced">
              <SfIcon :name="showAdvanced ? 'chevron-up' : 'chevron-down'" :size="13" />
              <span>{{ showAdvanced ? "收起高级路径设置" : "展开高级路径（运行缓存目录 / 独立环境）" }}</span>
            </button>

            <div v-if="showAdvanced" class="advanced-grid">
              <div class="field-group">
                <label for="rt-mineru-home-dir" class="field-label">
                  <span>MinerU 运行与校准缓存目录（可写）</span>
                  <span class="src-tag">{{ sourceLabel("mineru_home_dir") }}</span>
                </label>
                <input
                  id="rt-mineru-home-dir"
                  v-model="form.mineru_home_dir"
                  type="text"
                  class="input mono"
                  :disabled="isLocked('mineru_home_dir')"
                  placeholder="留空则使用 ./runtime/mineru-home（与只读模型盘分离）"
                />
              </div>

              <div class="field-group">
                <label for="rt-mineru-env-dir" class="field-label">
                  <span>独立 MinerU Python 环境目录</span>
                  <span class="src-tag">{{ sourceLabel("mineru_env_dir") }}</span>
                </label>
                <input
                  id="rt-mineru-env-dir"
                  v-model="form.mineru_env_dir"
                  type="text"
                  class="input mono"
                  :disabled="isLocked('mineru_env_dir')"
                  placeholder="留空则使用 ./runtime/mineru-env"
                />
              </div>
            </div>
          </section>

          <!-- Hardware Optimization Section -->
          <section class="panel-box">
            <div class="panel-head">
              <span class="panel-title">
                <SfIcon name="sliders" :size="14" />
                <span>硬件调度与性能优化</span>
              </span>
              <span class="src-tag">{{ sourceLabel("device_mode") }}</span>
            </div>

            <div class="device-cards">
              <button
                v-for="opt in deviceOptions"
                :key="opt.value"
                type="button"
                class="device-card"
                :class="{ active: form.device_mode === opt.value }"
                :disabled="isLocked('device_mode')"
                @click="form.device_mode = opt.value"
              >
                <div class="device-card-title">{{ opt.label }}</div>
                <div class="device-card-hint">{{ opt.hint }}</div>
              </button>
            </div>

            <div class="tuning-grid">
              <div class="field-group">
                <label for="rt-small-backend" class="field-label">
                  <span>小模型推理后端</span>
                  <span class="src-tag">{{ sourceLabel("small_backend") }}</span>
                </label>
                <select
                  id="rt-small-backend"
                  v-model="form.small_backend"
                  class="input"
                  :disabled="isLocked('small_backend')"
                >
                  <option v-for="b in backendOptions" :key="b.value" :value="b.value">
                    {{ b.label }}
                  </option>
                </select>
              </div>

              <div class="field-group">
                <label for="rt-intra-threads" class="field-label">
                  <span>算子内线程 intra_op（0=自动）</span>
                  <span class="src-tag">{{ sourceLabel("intra_op_threads") }}</span>
                </label>
                <input
                  id="rt-intra-threads"
                  v-model.number="form.intra_op_threads"
                  type="number"
                  min="0"
                  max="128"
                  class="input tabular"
                  :disabled="isLocked('intra_op_threads')"
                />
              </div>

              <div class="field-group">
                <label for="rt-inter-threads" class="field-label">
                  <span>算子间线程 inter_op</span>
                  <span class="src-tag">{{ sourceLabel("inter_op_threads") }}</span>
                </label>
                <input
                  id="rt-inter-threads"
                  v-model.number="form.inter_op_threads"
                  type="number"
                  min="0"
                  max="32"
                  class="input tabular"
                  :disabled="isLocked('inter_op_threads')"
                />
              </div>

              <div class="field-group">
                <label for="rt-worker-idle" class="field-label">
                  <span>常驻进程空闲回收（秒，0=单次）</span>
                  <span class="src-tag">{{ sourceLabel("worker_idle_timeout_sec") }}</span>
                </label>
                <input
                  id="rt-worker-idle"
                  v-model.number="form.worker_idle_timeout_sec"
                  type="number"
                  min="0"
                  max="86400"
                  class="input tabular"
                  :disabled="isLocked('worker_idle_timeout_sec')"
                />
              </div>
            </div>
          </section>

          <footer class="settings-footer">
            <button type="button" class="btn sm ghost" @click="emit('close')">取消</button>
            <div class="row" style="gap: 8px">
              <button
                type="button"
                class="btn sm"
                :disabled="probing || saving || !isWritable"
                @click="runProbe"
              >
                <SfIcon name="refresh" :size="13" />
                <span>{{ probing ? "校验中…" : "试检路径与硬件" }}</span>
              </button>
              <button
                type="button"
                class="btn sm primary"
                :disabled="saving || !isWritable"
                @click="saveSettings"
              >
                <SfIcon name="check" :size="13" />
                <span>{{ saving ? "保存中…" : "保存并生效" }}</span>
              </button>
            </div>
          </footer>
        </template>
      </div>
    </div>
  </Teleport>
</template>

<style scoped>
.settings-backdrop {
  position: fixed;
  inset: 0;
  background: rgba(0, 0, 0, 0.42);
  display: flex;
  align-items: center;
  justify-content: center;
  padding: 20px;
  z-index: 1200;
}

.settings-sheet {
  width: 100%;
  max-width: 760px;
  max-height: 90vh;
  overflow-y: auto;
  display: flex;
  flex-direction: column;
  gap: 14px;
  padding: 20px 22px;
  box-shadow: var(--shadow-lg);
}

.settings-head {
  display: flex;
  align-items: flex-start;
  justify-content: space-between;
  gap: 12px;
}

.settings-title {
  margin: 0;
  font-size: 17px;
  font-weight: 600;
  letter-spacing: -0.015em;
}

.settings-sub {
  margin: 4px 0 0;
  font-size: 12.5px;
  color: var(--ink-secondary);
}

.panel-box {
  border: 1px solid var(--line-subtle);
  border-radius: 12px;
  padding: 14px 16px;
  background: var(--bg-elevated, var(--surface-bg));
  display: flex;
  flex-direction: column;
  gap: 11px;
}

.panel-head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 10px;
  flex-wrap: wrap;
}

.panel-title {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  font-size: 13.5px;
  font-weight: 600;
}

.hw-grid {
  display: grid;
  grid-template-columns: repeat(2, minmax(0, 1fr));
  gap: 8px 14px;
}

.hw-item {
  display: flex;
  flex-direction: column;
  gap: 2px;
}

.hw-label {
  font-size: 11px;
  color: var(--ink-tertiary);
}

.hw-val {
  font-size: 12.5px;
  color: var(--ink-primary);
  word-break: break-word;
}

.gpu-chip {
  display: inline-block;
  margin-right: 8px;
}

.hw-warn {
  font-size: 12px;
  color: var(--danger, #c62828);
  padding-top: 4px;
}

.field-group {
  display: flex;
  flex-direction: column;
  gap: 5px;
}

.field-label {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
  font-size: 12px;
  font-weight: 500;
  color: var(--ink-secondary);
}

.src-tag {
  font-size: 11px;
  color: var(--ink-tertiary);
  font-weight: 400;
}

.field-hint {
  font-size: 11px;
  color: var(--ink-tertiary);
  word-break: break-all;
}

.mono {
  font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace;
}

.check-row {
  display: flex;
  align-items: center;
  gap: 8px;
  font-size: 12.5px;
  color: var(--ink-secondary);
  cursor: pointer;
}

.advanced-grid,
.tuning-grid {
  display: grid;
  grid-template-columns: repeat(2, minmax(0, 1fr));
  gap: 10px 14px;
}

.device-cards {
  display: grid;
  grid-template-columns: repeat(3, minmax(0, 1fr));
  gap: 8px;
}

.device-card {
  text-align: left;
  border: 1px solid var(--line-subtle);
  border-radius: 10px;
  padding: 10px 12px;
  background: transparent;
  cursor: pointer;
  transition: border-color 0.15s ease, background 0.15s ease;
}

.device-card.active {
  border-color: var(--accent);
  background: color-mix(in srgb, var(--accent) 8%, transparent);
}

.device-card:disabled {
  opacity: 0.6;
  cursor: not-allowed;
}

.device-card-title {
  font-size: 13px;
  font-weight: 600;
  color: var(--ink-primary);
}

.device-card-hint {
  margin-top: 4px;
  font-size: 11px;
  line-height: 1.4;
  color: var(--ink-secondary);
}

.settings-footer {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 12px;
  padding-top: 4px;
}

@media (max-width: 680px) {
  .hw-grid,
  .advanced-grid,
  .tuning-grid,
  .device-cards {
    grid-template-columns: 1fr;
  }
}
</style>
