<script setup lang="ts">
import { computed } from "vue";
import type { JobStatusRecord } from "../../types/api";
import SfIcon from "./SfIcon.vue";

const props = defineProps<{
  job: JobStatusRecord | null;
  elapsedSeconds: number;
  canceling: boolean;
}>();

const emit = defineEmits<{
  (e: "cancel"): void;
  (e: "resume"): void;
  (e: "open-result", resultId: string): void;
  (e: "dismiss"): void;
}>();

const stageLabel = computed(() => {
  if (!props.job) return "";
  switch (props.job.current_phase) {
    case "native_fast_path":
      return "原生正文极速提取";
    case "mineru_extract":
      return "OCR 版面识别";
    case "table_upgrade_basic":
      return "表格页智能升档 (Basic)";
    case "tier_upgrade_standard":
      return "疑难页 VLM 精查 (Standard)";
    case "tier_upgrade_advanced":
      return "疑难页深度精查 (Advanced)";
    case "visual_render":
      return "页面视觉特征提取";
    default:
      break;
  }
  switch (props.job.stage) {
    case "INVENTORY":
      return "冻结输入快照";
    case "EXTRACT":
      return "解析与特征提取";
    case "MATCH":
      return "执行查同/找异比对";
    case "ENRICH":
      return "定位与证据汇总";
    case "FINALIZE":
      return "写入冻结结果";
    default:
      return props.job.stage;
  }
});

const isActive = computed(
  () =>
    props.job !== null &&
    (props.job.status === "QUEUED" ||
      props.job.status === "RUNNING" ||
      props.job.status === "CANCELING")
);

function formatDuration(seconds: number): string {
  const s = Math.max(0, Math.floor(seconds));
  const mins = Math.floor(s / 60);
  const secs = s % 60;
  return mins > 0 ? `${mins}m ${secs < 10 ? "0" : ""}${secs}s` : `${secs}s`;
}

const elapsedText = computed(() => formatDuration(props.elapsedSeconds));

const hasDeterminateProgress = computed(
  () =>
    props.job !== null &&
    typeof props.job.progress_pct === "number" &&
    props.job.progress_pct >= 0 &&
    (props.job.total_units ?? 0) > 0 &&
    props.job.status === "RUNNING"
);

const progressPctClamped = computed(() => {
  const pct = props.job?.progress_pct;
  if (typeof pct !== "number") return 0;
  return Math.max(2, Math.min(100, Math.round(pct)));
});

const unitsSummary = computed(() => {
  if (!props.job) return "";
  const done = props.job.completed_units;
  const total = props.job.total_units;
  if (typeof total === "number" && total > 0) {
    const pct =
      typeof props.job.progress_pct === "number" ? ` (${Math.round(props.job.progress_pct)}%)` : "";
    return `${done}/${total} 单元${pct}`;
  }
  return `已处理 ${done} 单元`;
});

const etaText = computed(() => {
  const eta = props.job?.eta_seconds;
  if (!isActive.value || typeof eta !== "number" || eta <= 0) return "";
  return ` · 剩余约 ${formatDuration(eta)}`;
});
</script>

<template>
  <div v-if="job" class="activity-dock" role="status" aria-live="polite">
    <div class="activity-pill">
      <span class="status-dot" :class="job.status.toLowerCase()" />

      <div class="activity-info">
        <div class="activity-title">
          <span v-if="isActive">{{ stageLabel }}</span>
          <span v-else-if="job.status === 'SUCCEEDED'">比对已完成</span>
          <span v-else-if="job.status === 'PAUSED'">任务已暂停</span>
          <span v-else-if="job.status === 'CANCELED'">任务已取消</span>
          <span v-else>任务执行失败</span>
          <span class="activity-meta tabular">
            · {{ unitsSummary }} · {{ elapsedText }}{{ etaText }}
          </span>
        </div>
        <div
          v-if="isActive && job.current_input_name"
          class="activity-sub"
          :title="job.current_input_name"
        >
          当前文档：{{ job.current_input_name }}
        </div>
        <div v-if="isActive" class="progress-bar">
          <div
            v-if="hasDeterminateProgress"
            class="progress-fill"
            :style="{ width: `${progressPctClamped}%` }"
          />
          <div v-else class="progress-indeterminate" />
        </div>
        <div v-else-if="job.error_message" class="activity-error">
          {{ job.error_message }}
        </div>
      </div>

      <div class="activity-actions">
        <button
          v-if="isActive"
          type="button"
          class="dock-btn subtle"
          :disabled="canceling"
          @click="emit('cancel')"
        >
          <SfIcon name="stop" :size="12" />
          <span>{{ canceling ? "取消中" : "取消" }}</span>
        </button>

        <button
          v-if="job.status === 'PAUSED'"
          type="button"
          class="dock-btn accent"
          @click="emit('resume')"
        >
          <SfIcon name="play" :size="12" />
          <span>继续执行</span>
        </button>

        <button
          v-if="job.status === 'SUCCEEDED' && job.result_id"
          type="button"
          class="dock-btn accent"
          @click="emit('open-result', job.result_id)"
        >
          <span>查看结果</span>
          <SfIcon name="chevron-right" :size="13" />
        </button>

        <button
          v-if="!isActive"
          type="button"
          class="dock-close"
          aria-label="关闭进度条"
          @click="emit('dismiss')"
        >
          <SfIcon name="x" :size="13" />
        </button>
      </div>
    </div>
  </div>
</template>

<style scoped>
.activity-dock {
  position: fixed;
  left: 50%;
  bottom: 20px;
  transform: translateX(-50%);
  z-index: 90;
  max-width: calc(100vw - 32px);
}

.activity-pill {
  display: flex;
  align-items: center;
  gap: 12px;
  padding: 10px 14px 10px 16px;
  border-radius: 999px;
  background: var(--bg-popover);
  -webkit-backdrop-filter: saturate(180%) blur(26px);
  backdrop-filter: saturate(180%) blur(26px);
  border: 1px solid var(--border-hairline);
  box-shadow: var(--shadow-lg);
  min-width: 320px;
}

.status-dot {
  width: 9px;
  height: 9px;
  border-radius: 999px;
  flex-shrink: 0;
  background: var(--accent);
}

.status-dot.running,
.status-dot.queued {
  background: var(--accent);
  box-shadow: 0 0 0 4px var(--accent-soft);
}

.status-dot.succeeded {
  background: var(--diff-add-ink);
}

.status-dot.failed {
  background: var(--diff-del-ink);
}

.status-dot.paused,
.status-dot.canceled {
  background: var(--diff-mod-ink);
}

.activity-info {
  flex: 1;
  min-width: 0;
}

.activity-title {
  font-size: 13px;
  font-weight: 600;
  color: var(--ink-primary);
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
}

.activity-meta {
  font-weight: 400;
  color: var(--ink-tertiary);
  font-size: 12px;
}

.activity-sub {
  margin-top: 2px;
  font-size: 11.5px;
  color: var(--ink-tertiary);
  max-width: 380px;
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
}

.activity-error {
  font-size: 12px;
  color: var(--diff-del-ink);
  max-width: 340px;
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
}

.progress-bar {
  margin-top: 5px;
  height: 3px;
  border-radius: 999px;
  background: var(--bg-well);
  overflow: hidden;
  position: relative;
}

.progress-fill {
  position: absolute;
  top: 0;
  left: 0;
  bottom: 0;
  border-radius: 999px;
  background: var(--accent);
  transition: width 0.35s ease;
}

.progress-indeterminate {
  position: absolute;
  top: 0;
  bottom: 0;
  width: 38%;
  border-radius: 999px;
  background: var(--accent);
  animation: slide-progress 1.25s ease-in-out infinite;
}

@keyframes slide-progress {
  0% {
    left: -40%;
  }
  100% {
    left: 100%;
  }
}

.activity-actions {
  display: flex;
  align-items: center;
  gap: 6px;
}

.dock-btn {
  appearance: none;
  border: none;
  border-radius: 999px;
  padding: 5px 11px;
  font-size: 12px;
  font-weight: 600;
  cursor: pointer;
  display: inline-flex;
  align-items: center;
  gap: 4px;
}

.dock-btn.accent {
  background: var(--accent);
  color: #ffffff;
}

.dock-btn.subtle {
  background: var(--bg-well);
  color: var(--ink-primary);
}

.dock-close {
  appearance: none;
  border: none;
  background: transparent;
  color: var(--ink-tertiary);
  width: 26px;
  height: 26px;
  border-radius: 999px;
  cursor: pointer;
  display: inline-flex;
  align-items: center;
  justify-content: center;
}

.dock-close:hover {
  background: var(--bg-well);
  color: var(--ink-primary);
}
</style>
