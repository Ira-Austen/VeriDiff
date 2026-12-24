<script setup lang="ts">
import SfIcon, { type IconName } from "./SfIcon.vue";

export interface SegmentOption {
  value: string;
  label: string;
  icon?: IconName;
  badge?: string | number;
  disabled?: boolean;
}

defineProps<{
  modelValue: string;
  options: SegmentOption[];
  size?: "sm" | "md";
  ariaLabel?: string;
}>();

const emit = defineEmits<{
  (e: "update:modelValue", value: string): void;
}>();
</script>

<template>
  <div
    class="seg-track"
    :class="{ compact: size === 'sm' }"
    role="tablist"
    :aria-label="ariaLabel"
  >
    <button
      v-for="opt in options"
      :key="opt.value"
      type="button"
      role="tab"
      class="seg-btn"
      :class="{ active: modelValue === opt.value }"
      :aria-selected="modelValue === opt.value"
      :disabled="opt.disabled"
      @click="emit('update:modelValue', opt.value)"
    >
      <SfIcon v-if="opt.icon" :name="opt.icon" :size="size === 'sm' ? 13 : 14" />
      <span>{{ opt.label }}</span>
      <span v-if="opt.badge !== undefined && opt.badge !== ''" class="seg-badge tabular">
        {{ opt.badge }}
      </span>
    </button>
  </div>
</template>

<style scoped>
.seg-track {
  display: inline-flex;
  align-items: center;
  padding: 3px;
  border-radius: 10px;
  background: var(--bg-well);
  border: 1px solid var(--border-subtle);
  gap: 2px;
  max-width: 100%;
  overflow-x: auto;
  scrollbar-width: none;
  -ms-overflow-style: none;
}

.seg-track::-webkit-scrollbar {
  display: none;
}

.seg-track.compact {
  padding: 2px;
  border-radius: 8px;
}

.seg-btn {
  appearance: none;
  -webkit-appearance: none;
  border: none;
  background: transparent;
  color: var(--ink-secondary);
  padding: 6px 12px;
  border-radius: 7.5px;
  font-size: 12.5px;
  font-weight: 500;
  line-height: 1.25;
  cursor: pointer;
  display: inline-flex;
  align-items: center;
  gap: 6px;
  white-space: nowrap;
  transition: background-color 160ms var(--ease-apple), color 160ms ease, box-shadow 160ms ease;
}

.seg-track.compact .seg-btn {
  padding: 4px 9px;
  font-size: 12px;
  border-radius: 6px;
}

.seg-btn:hover:not(.active):not(:disabled) {
  color: var(--ink-primary);
}

.seg-btn.active {
  background: var(--bg-surface);
  color: var(--ink-primary);
  font-weight: 600;
  box-shadow: var(--shadow-segment);
}

.seg-btn:disabled {
  opacity: 0.4;
  cursor: not-allowed;
}

.seg-badge {
  font-size: 11px;
  padding: 0 5px;
  border-radius: 999px;
  background: var(--bg-well);
  color: var(--ink-tertiary);
}

.seg-btn.active .seg-badge {
  background: var(--accent-soft);
  color: var(--accent);
}
</style>
