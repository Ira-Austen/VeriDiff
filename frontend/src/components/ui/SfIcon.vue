<script setup lang="ts">
export type IconName =
  | "compare"
  | "layers"
  | "folder"
  | "folder-tree"
  | "library"
  | "history"
  | "grid"
  | "list"
  | "image"
  | "file"
  | "upload"
  | "plus"
  | "trash"
  | "swap"
  | "play"
  | "stop"
  | "refresh"
  | "check"
  | "check-circle"
  | "x"
  | "alert"
  | "download"
  | "sun"
  | "moon"
  | "monitor"
  | "sidebar"
  | "chevron-left"
  | "chevron-right"
  | "chevron-down"
  | "chevron-up"
  | "zoom-in"
  | "zoom-out"
  | "maximize"
  | "split"
  | "eye"
  | "sliders"
  | "search"
  | "sparkle"
  | "link"
  | "lock"
  | "shield"
  | "arrow-left";

withDefaults(
  defineProps<{
    name: IconName;
    size?: number;
  }>(),
  { size: 16 }
);
</script>

<template>
  <svg
    :width="size"
    :height="size"
    viewBox="0 0 20 20"
    fill="none"
    stroke="currentColor"
    stroke-width="1.55"
    stroke-linecap="round"
    stroke-linejoin="round"
    aria-hidden="true"
    style="flex-shrink: 0; display: inline-block"
  >
    <template v-if="name === 'compare'">
      <rect x="2.5" y="3.5" width="6" height="13" rx="1.5" />
      <rect x="11.5" y="3.5" width="6" height="13" rx="1.5" />
      <path d="M10 2v16" stroke-dasharray="1.5 2" />
    </template>
    <template v-else-if="name === 'layers'">
      <path d="M10 3L2.5 7l7.5 4 7.5-4L10 3z" />
      <path d="M2.5 10.5l7.5 4 7.5-4" />
      <path d="M2.5 14l7.5 4 7.5-4" />
    </template>
    <template v-else-if="name === 'folder'">
      <path d="M2.5 5.5A1.5 1.5 0 0 1 4 4h3.5l1.6 1.8H16a1.5 1.5 0 0 1 1.5 1.5v7.2A1.5 1.5 0 0 1 16 16H4a1.5 1.5 0 0 1-1.5-1.5V5.5z" />
    </template>
    <template v-else-if="name === 'folder-tree'">
      <path d="M3 4.5h4.5l1.2 1.5H15a1 1 0 0 1 1 1v2.5a1 1 0 0 1-1 1H4a1 1 0 0 1-1-1V4.5z" />
      <path d="M6.5 10.5v4.5h4" />
      <rect x="10.5" y="13" width="6.5" height="4" rx="1" />
    </template>
    <template v-else-if="name === 'library'">
      <rect x="3" y="3.5" width="3.5" height="13" rx="0.8" />
      <rect x="8.25" y="3.5" width="3.5" height="13" rx="0.8" />
      <path d="M14 4l3.2 12.2-2.6.7L11.4 4.7 14 4z" />
    </template>
    <template v-else-if="name === 'history'">
      <path d="M3.5 10a6.5 6.5 0 1 0 1.9-4.6L3.5 7.2" />
      <path d="M3.5 3.8v3.4h3.4" />
      <path d="M10 6.5V10l2.4 1.6" />
    </template>
    <template v-else-if="name === 'grid'">
      <rect x="3" y="3" width="5.8" height="5.8" rx="1.2" />
      <rect x="11.2" y="3" width="5.8" height="5.8" rx="1.2" />
      <rect x="3" y="11.2" width="5.8" height="5.8" rx="1.2" />
      <rect x="11.2" y="11.2" width="5.8" height="5.8" rx="1.2" />
    </template>
    <template v-else-if="name === 'list'">
      <path d="M6.5 5.5h10.5M6.5 10h10.5M6.5 14.5h10.5" />
      <circle cx="3.5" cy="5.5" r="0.8" fill="currentColor" stroke="none" />
      <circle cx="3.5" cy="10" r="0.8" fill="currentColor" stroke="none" />
      <circle cx="3.5" cy="14.5" r="0.8" fill="currentColor" stroke="none" />
    </template>
    <template v-else-if="name === 'image'">
      <rect x="2.5" y="3.5" width="15" height="13" rx="2" />
      <circle cx="7" cy="7.5" r="1.3" />
      <path d="M3.5 14.5l4-4 3 2.8 2.5-2.3 3.5 3.5" />
    </template>
    <template v-else-if="name === 'file'">
      <path d="M5 2.8h6.2L15.5 7v10.2a1 1 0 0 1-1 1H5a1 1 0 0 1-1-1V3.8a1 1 0 0 1 1-1z" />
      <path d="M11 2.8V7h4.5" />
    </template>
    <template v-else-if="name === 'upload'">
      <path d="M10 13V4" />
      <path d="M6.5 7.2L10 3.7l3.5 3.5" />
      <path d="M3.5 13.5v2a1.5 1.5 0 0 0 1.5 1.5h10a1.5 1.5 0 0 0 1.5-1.5v-2" />
    </template>
    <template v-else-if="name === 'plus'">
      <path d="M10 4v12M4 10h12" />
    </template>
    <template v-else-if="name === 'trash'">
      <path d="M3.8 5.5h12.4M7.5 5.5V4a1 1 0 0 1 1-1h3a1 1 0 0 1 1 1v1.5" />
      <path d="M5.5 5.5l.8 10.5a1.2 1.2 0 0 0 1.2 1h5a1.2 1.2 0 0 0 1.2-1l.8-10.5" />
    </template>
    <template v-else-if="name === 'swap'">
      <path d="M4 7h12M13 4l3 3-3 3" />
      <path d="M16 13H4M7 10l-3 3 3 3" />
    </template>
    <template v-else-if="name === 'play'">
      <path d="M6 4.2l10 5.8-10 5.8V4.2z" fill="currentColor" stroke="none" />
    </template>
    <template v-else-if="name === 'stop'">
      <rect x="5" y="5" width="10" height="10" rx="1.8" fill="currentColor" stroke="none" />
    </template>
    <template v-else-if="name === 'refresh'">
      <path d="M16.2 7.2A6.5 6.5 0 0 0 4.5 6.8" />
      <path d="M16.5 3.8v3.6h-3.6" />
      <path d="M3.8 12.8a6.5 6.5 0 0 0 11.7.4" />
      <path d="M3.5 16.2v-3.6h3.6" />
    </template>
    <template v-else-if="name === 'check'">
      <path d="M4.2 10.4l3.8 3.8 7.8-8.4" />
    </template>
    <template v-else-if="name === 'check-circle'">
      <circle cx="10" cy="10" r="7.2" />
      <path d="M6.8 10.2l2.2 2.2 4.4-4.8" />
    </template>
    <template v-else-if="name === 'x'">
      <path d="M5 5l10 10M15 5L5 15" />
    </template>
    <template v-else-if="name === 'alert'">
      <path d="M10 3.2L2.5 16.2h15L10 3.2z" />
      <path d="M10 8.2v3.6" />
      <circle cx="10" cy="14" r="0.7" fill="currentColor" stroke="none" />
    </template>
    <template v-else-if="name === 'download'">
      <path d="M10 3.5v9" />
      <path d="M6.5 9.2L10 12.7l3.5-3.5" />
      <path d="M3.5 14v1.5A1.5 1.5 0 0 0 5 17h10a1.5 1.5 0 0 0 1.5-1.5V14" />
    </template>
    <template v-else-if="name === 'sun'">
      <circle cx="10" cy="10" r="3.2" />
      <path d="M10 2.5v2M10 15.5v2M2.5 10h2M15.5 10h2M4.7 4.7l1.4 1.4M13.9 13.9l1.4 1.4M15.3 4.7l-1.4 1.4M6.1 13.9l-1.4 1.4" />
    </template>
    <template v-else-if="name === 'moon'">
      <path d="M15.8 12.4A6.2 6.2 0 0 1 7.6 4.2a6.4 6.4 0 1 0 8.2 8.2z" />
    </template>
    <template v-else-if="name === 'monitor'">
      <rect x="2.5" y="3.5" width="15" height="10.2" rx="1.6" />
      <path d="M7.2 16.8h5.6M10 13.7v3.1" />
    </template>
    <template v-else-if="name === 'sidebar'">
      <rect x="2.5" y="3.5" width="15" height="13" rx="2" />
      <path d="M7.5 3.5v13" />
    </template>
    <template v-else-if="name === 'chevron-left'">
      <path d="M12.2 4.8L7 10l5.2 5.2" />
    </template>
    <template v-else-if="name === 'chevron-right'">
      <path d="M7.8 4.8L13 10l-5.2 5.2" />
    </template>
    <template v-else-if="name === 'chevron-down'">
      <path d="M4.8 7.8L10 13l5.2-5.2" />
    </template>
    <template v-else-if="name === 'chevron-up'">
      <path d="M4.8 12.2L10 7l5.2 5.2" />
    </template>
    <template v-else-if="name === 'zoom-in'">
      <circle cx="9" cy="9" r="5.5" />
      <path d="M13.2 13.2L17 17M9 6.5v5M6.5 9h5" />
    </template>
    <template v-else-if="name === 'zoom-out'">
      <circle cx="9" cy="9" r="5.5" />
      <path d="M13.2 13.2L17 17M6.5 9h5" />
    </template>
    <template v-else-if="name === 'maximize'">
      <path d="M3.5 7.5v-4h4M16.5 7.5v-4h-4M3.5 12.5v4h4M16.5 12.5v4h-4" />
    </template>
    <template v-else-if="name === 'split'">
      <rect x="2.5" y="3.5" width="15" height="13" rx="2" />
      <path d="M10 3.5v13" />
    </template>
    <template v-else-if="name === 'eye'">
      <path d="M2.2 10s3-5 7.8-5 7.8 5 7.8 5-3 5-7.8 5-7.8-5-7.8-5z" />
      <circle cx="10" cy="10" r="2.2" />
    </template>
    <template v-else-if="name === 'sliders'">
      <path d="M3.5 5.5h13M3.5 10h13M3.5 14.5h13" />
      <circle cx="7" cy="5.5" r="1.5" fill="var(--bg-surface)" />
      <circle cx="13" cy="10" r="1.5" fill="var(--bg-surface)" />
      <circle cx="8.5" cy="14.5" r="1.5" fill="var(--bg-surface)" />
    </template>
    <template v-else-if="name === 'search'">
      <circle cx="9" cy="9" r="5.5" />
      <path d="M13.2 13.2L17 17" />
    </template>
    <template v-else-if="name === 'sparkle'">
      <path d="M10 2.5l1.8 5.2L17 9.5l-5.2 1.8L10 16.5l-1.8-5.2L3 9.5l5.2-1.8L10 2.5z" />
    </template>
    <template v-else-if="name === 'link'">
      <path d="M8.5 11.5l3-3M6.8 9.2l-1.6 1.6a3 3 0 0 0 4.2 4.2l1.6-1.6M13.2 10.8l1.6-1.6a3 3 0 0 0-4.2-4.2L9 6.6" />
    </template>
    <template v-else-if="name === 'lock'">
      <rect x="4" y="9" width="12" height="8" rx="1.8" />
      <path d="M6.8 9V6.5a3.2 3.2 0 0 1 6.4 0V9" />
    </template>
    <template v-else-if="name === 'shield'">
      <path d="M10 2.6l6 2.4v4.8c0 3.7-2.6 6.4-6 7.6-3.4-1.2-6-3.9-6-7.6V5l6-2.4z" />
    </template>
    <template v-else-if="name === 'arrow-left'">
      <path d="M15.5 10H4.5M9 5.5L4.5 10 9 14.5" />
    </template>
  </svg>
</template>
