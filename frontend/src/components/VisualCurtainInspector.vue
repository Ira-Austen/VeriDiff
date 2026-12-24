<script setup lang="ts">
import { computed, nextTick, onBeforeUnmount, onMounted, ref, watch } from "vue";
import { api } from "../api/client";
import type { EvidenceItem, UnitPreviewResponse, VisualOverlayResponse } from "../types/api";
import SegmentedControl, { type SegmentOption } from "./ui/SegmentedControl.vue";
import SfIcon from "./ui/SfIcon.vue";

const props = defineProps<{
  projectId: string;
  resultId: string;
  pairId: string;
  inputAId: string;
  inputBId: string;
  pageA: number;
  pageB: number;
  totalPagesA?: number;
  totalPagesB?: number;
  evidence: EvidenceItem[];
  activeEvidenceId: string | null;
}>();

const emit = defineEmits<{
  (e: "update:pageA", page: number): void;
  (e: "update:pageB", page: number): void;
}>();

type PageViewMode = "original" | "ocr" | "plain";
type VisualMode = "curtain" | "overlay" | "blink" | "side_by_side";

const viewMode = ref<VisualMode>("curtain");
const wipePercent = ref(50);
const showBoxes = ref(true);
const showSeals = ref(true);

// Zoom & Pan state (shared / linked across curtain, overlay, blink, side-by-side)
const zoom = ref(1);
const panX = ref(0);
const panY = ref(0);
const isPanning = ref(false);
const panStart = ref({ x: 0, y: 0, ox: 0, oy: 0 });
const draggingCurtain = ref(false);
const stageEl = ref<HTMLDivElement | null>(null);

// Blink mode state
const blinkSide = ref<"A" | "B">("A");
const autoBlink = ref(false);
let blinkTimer: number | null = null;

// Page lock for synchronized page stepping
const lockPages = ref(true);

const previewA = ref<UnitPreviewResponse | null>(null);
const previewB = ref<UnitPreviewResponse | null>(null);
const pageViewA = ref<PageViewMode>("original");
const pageViewB = ref<PageViewMode>("original");
const altImageA = ref("");
const altImageB = ref("");
const viewErrorA = ref("");
const viewErrorB = ref("");
const visualOverlay = ref<VisualOverlayResponse | null>(null);
const visualUnavailableReason = ref<string | null>(null);
const loading = ref(false);

const canvasA = ref<HTMLCanvasElement | null>(null);
const canvasB = ref<HTMLCanvasElement | null>(null);
const imgAEl = ref<HTMLImageElement | null>(null);
const imgBEl = ref<HTMLImageElement | null>(null);

function canShowPlain(preview: UnitPreviewResponse | null): boolean {
  return Boolean(
    preview?.annotation_pixels_changed &&
      (preview.pdf_annotations?.length ?? 0) > (preview.ocr_hidden_seals ?? 0)
  );
}

const canPlainA = computed(() => canShowPlain(previewA.value));
const canPlainB = computed(() => canShowPlain(previewB.value));
const sealCountA = computed(() => previewA.value?.seal_blocks?.length ?? 0);
const sealCountB = computed(() => previewB.value?.seal_blocks?.length ?? 0);
const hasAnySeals = computed(() => sealCountA.value > 0 || sealCountB.value > 0);
const hasViewControlsA = computed(() =>
  Boolean(previewA.value?.ocr_hidden_seals || canPlainA.value)
);
const hasViewControlsB = computed(() =>
  Boolean(previewB.value?.ocr_hidden_seals || canPlainB.value)
);

const activeImageA = computed(() =>
  pageViewA.value === "original" ? previewA.value?.image_data_uri ?? "" : altImageA.value
);
const activeImageB = computed(() =>
  pageViewB.value === "original" ? previewB.value?.image_data_uri ?? "" : altImageB.value
);
const curtainImageB = computed(() => {
  if (pageViewB.value === "original" && visualOverlay.value?.aligned_b_data_uri) {
    return visualOverlay.value.aligned_b_data_uri;
  }
  return activeImageB.value;
});
const usingAlignedCurtain = computed(
  () => pageViewB.value === "original" && Boolean(visualOverlay.value?.aligned_b_data_uri)
);
const curtainEnabled = computed(() =>
  Boolean(previewA.value?.image_data_uri && previewB.value?.image_data_uri)
);
const registration = computed(() => visualOverlay.value?.registration ?? null);
const isAffineRegistered = computed(() => registration.value?.method === "affine_block_ncc");

const modeOptions = computed<SegmentOption[]>(() => [
  { value: "curtain", label: "卷帘", icon: "compare", disabled: !curtainEnabled.value },
  { value: "overlay", label: "差分叠图", icon: "layers", disabled: !visualOverlay.value },
  { value: "blink", label: "闪烁", icon: "eye", disabled: !curtainEnabled.value },
  { value: "side_by_side", label: "双页联动", icon: "split" },
]);

const transformStyle = computed(() => ({
  transform: `translate(${panX.value}px, ${panY.value}px) scale(${zoom.value})`,
  transformOrigin: "center center",
}));

const maxA = computed(() => Math.max(props.totalPagesA || 1, props.pageA));
const maxB = computed(() => Math.max(props.totalPagesB || 1, props.pageB));

function stepPage(side: "A" | "B" | "both", delta: number) {
  if (side === "both" || (lockPages.value && side === "A")) {
    const na = Math.min(maxA.value, Math.max(1, props.pageA + delta));
    const nb = Math.min(maxB.value, Math.max(1, props.pageB + delta));
    if (na !== props.pageA) emit("update:pageA", na);
    if (nb !== props.pageB) emit("update:pageB", nb);
    return;
  }
  if (side === "A") {
    const na = Math.min(maxA.value, Math.max(1, props.pageA + delta));
    if (na !== props.pageA) emit("update:pageA", na);
  } else {
    const nb = Math.min(maxB.value, Math.max(1, props.pageB + delta));
    if (nb !== props.pageB) emit("update:pageB", nb);
  }
}

function setZoom(next: number) {
  const clamped = Math.min(5, Math.max(0.25, Math.round(next * 100) / 100));
  zoom.value = clamped;
  if (clamped <= 1) {
    panX.value = 0;
    panY.value = 0;
  }
}

function resetView() {
  zoom.value = 1;
  panX.value = 0;
  panY.value = 0;
}

function onWheelZoom(e: WheelEvent) {
  if (!e.ctrlKey && !e.metaKey && zoom.value === 1 && Math.abs(e.deltaY) < 4) return;
  e.preventDefault();
  const factor = e.deltaY < 0 ? 1.14 : 1 / 1.14;
  setZoom(zoom.value * factor);
}

function onCanvasPointerDown(e: PointerEvent) {
  if (draggingCurtain.value) return;
  if (zoom.value <= 1 && viewMode.value !== "side_by_side") return;
  isPanning.value = true;
  panStart.value = { x: e.clientX, y: e.clientY, ox: panX.value, oy: panY.value };
  (e.currentTarget as HTMLElement).setPointerCapture(e.pointerId);
}

function onCanvasPointerMove(e: PointerEvent) {
  if (draggingCurtain.value && stageEl.value) {
    const rect = stageEl.value.getBoundingClientRect();
    if (rect.width > 0) {
      const pct = ((e.clientX - rect.left) / rect.width) * 100;
      wipePercent.value = Math.min(100, Math.max(0, Math.round(pct * 10) / 10));
    }
    return;
  }
  if (!isPanning.value) return;
  panX.value = panStart.value.ox + (e.clientX - panStart.value.x);
  panY.value = panStart.value.oy + (e.clientY - panStart.value.y);
}

function onCanvasPointerUp(e: PointerEvent) {
  if (draggingCurtain.value) {
    draggingCurtain.value = false;
  }
  if (isPanning.value) {
    isPanning.value = false;
    try {
      (e.currentTarget as HTMLElement).releasePointerCapture(e.pointerId);
    } catch {
      // ignore if already released
    }
  }
}

function startCurtainDrag(e: PointerEvent) {
  e.stopPropagation();
  draggingCurtain.value = true;
  (e.currentTarget as HTMLElement).setPointerCapture(e.pointerId);
}

function stopCurtainDrag(e: PointerEvent) {
  draggingCurtain.value = false;
  try {
    (e.currentTarget as HTMLElement).releasePointerCapture(e.pointerId);
  } catch {
    // ignore
  }
}

function onKeyDown(e: KeyboardEvent) {
  const tag = (e.target as HTMLElement | null)?.tagName;
  if (tag === "INPUT" || tag === "TEXTAREA" || tag === "SELECT") return;
  if (viewMode.value === "blink" && e.code === "Space") {
    e.preventDefault();
    blinkSide.value = blinkSide.value === "A" ? "B" : "A";
  }
}

watch(autoBlink, (on) => {
  if (blinkTimer !== null) {
    window.clearInterval(blinkTimer);
    blinkTimer = null;
  }
  if (on) {
    blinkTimer = window.setInterval(() => {
      blinkSide.value = blinkSide.value === "A" ? "B" : "A";
    }, 750);
  }
});

watch(viewMode, (m) => {
  if (m !== "blink") autoBlink.value = false;
});

let requestId = 0;

async function loadVisuals() {
  const current = ++requestId;
  loading.value = true;
  previewA.value = null;
  previewB.value = null;
  pageViewA.value = "original";
  pageViewB.value = "original";
  altImageA.value = "";
  altImageB.value = "";
  viewErrorA.value = "";
  viewErrorB.value = "";
  visualUnavailableReason.value = null;
  visualOverlay.value = null;
  try {
    const [pA, pB] = await Promise.all([
      api.getUnitPreview(props.projectId, props.resultId, props.inputAId, props.pageA),
      api.getUnitPreview(props.projectId, props.resultId, props.inputBId, props.pageB),
    ]);
    if (current !== requestId) return;
    previewA.value = pA;
    previewB.value = pB;

    if (!pA.image_data_uri || !pB.image_data_uri) {
      visualUnavailableReason.value = `缺少双侧物理页渲染图（A=${pA.detected_format}, B=${pB.detected_format}），已切换至并排文本对照。`;
      viewMode.value = "side_by_side";
      return;
    }

    const overlay = await api.getPairVisualOverlay(
      props.projectId,
      props.resultId,
      props.pairId,
      props.pageA,
      props.pageB
    );
    if (current === requestId) visualOverlay.value = overlay;
  } catch (err) {
    if (current !== requestId) return;
    const reason = curtainEnabled.value ? "差分叠图不可用" : "预览不可用";
    visualUnavailableReason.value = err instanceof Error ? `${reason}：${err.message}` : reason;
    if (!curtainEnabled.value || viewMode.value === "overlay") viewMode.value = "side_by_side";
  } finally {
    if (current === requestId) {
      loading.value = false;
      await nextTick();
      drawAllBoxes();
    }
  }
}

watch([pageViewA, previewA], async ([mode, orig], _, onCleanup) => {
  viewErrorA.value = "";
  altImageA.value = "";
  if (mode === "original" || !orig) return;
  let active = true;
  onCleanup(() => {
    active = false;
  });
  try {
    const data = await api.getUnitPreview(
      props.projectId,
      props.resultId,
      props.inputAId,
      props.pageA,
      mode
    );
    if (data.view !== mode || !data.image_data_uri) throw new Error("底图不可用");
    if (active) altImageA.value = data.image_data_uri;
  } catch (err) {
    if (active) viewErrorA.value = err instanceof Error ? err.message : "无法加载底图";
  }
});

watch([pageViewB, previewB], async ([mode, orig], _, onCleanup) => {
  viewErrorB.value = "";
  altImageB.value = "";
  if (mode === "original" || !orig) return;
  let active = true;
  onCleanup(() => {
    active = false;
  });
  try {
    const data = await api.getUnitPreview(
      props.projectId,
      props.resultId,
      props.inputBId,
      props.pageB,
      mode
    );
    if (data.view !== mode || !data.image_data_uri) throw new Error("底图不可用");
    if (active) altImageB.value = data.image_data_uri;
  } catch (err) {
    if (active) viewErrorB.value = err instanceof Error ? err.message : "无法加载底图";
  }
});

function drawBoxesOnCanvas(
  canvas: HTMLCanvasElement | null,
  img: HTMLImageElement | null,
  side: "A" | "B",
  preview: UnitPreviewResponse | null
) {
  if (!canvas || !img) return;
  const w = img.clientWidth;
  const h = img.clientHeight;
  if (w <= 0 || h <= 0) return;
  canvas.width = w;
  canvas.height = h;
  const ctx = canvas.getContext("2d");
  if (!ctx) return;
  ctx.clearRect(0, 0, w, h);
  if (!preview) return;

  if (showBoxes.value && preview.display_width && preview.display_height) {
    const dw = preview.display_width;
    const dh = preview.display_height;
    ctx.setLineDash([]);
    for (let k = 0; k < props.evidence.length; k += 1) {
      const ev = props.evidence[k];
      const isActive = ev.evidence_id === props.activeEvidenceId;
      for (let m = 0; m < ev.anchors.length; m += 1) {
        const anc = ev.anchors[m];
        if (anc.side !== side || anc.unit_index !== preview.unit_index || !anc.polygon_json) continue;
        try {
          const pts = JSON.parse(anc.polygon_json) as Array<[number, number]>;
          if (!Array.isArray(pts) || pts.length < 3) continue;
          ctx.beginPath();
          for (let i = 0; i < pts.length; i += 1) {
            const sx = (pts[i][0] / dw) * w;
            const sy = (pts[i][1] / dh) * h;
            if (i === 0) ctx.moveTo(sx, sy);
            else ctx.lineTo(sx, sy);
          }
          ctx.closePath();
          ctx.strokeStyle = isActive ? "#0071e3" : "#ff3b30";
          ctx.lineWidth = isActive ? 2.5 : 1.5;
          ctx.fillStyle = isActive ? "rgba(0, 113, 227, 0.16)" : "rgba(255, 59, 48, 0.1)";
          ctx.fill();
          ctx.stroke();
        } catch {
          // ignore malformed polygon
        }
      }
    }
  }

  if (showSeals.value && preview.seal_blocks && preview.seal_blocks.length) {
    ctx.save();
    ctx.setLineDash([6, 4]);
    ctx.strokeStyle = "#ff9f0a";
    ctx.fillStyle = "rgba(255, 159, 10, 0.12)";
    ctx.lineWidth = 2;
    for (let i = 0; i < preview.seal_blocks.length; i += 1) {
      const seal = preview.seal_blocks[i];
      if (!seal.bbox) continue;
      const rx = seal.bbox[0] * w;
      const ry = seal.bbox[1] * h;
      const rw = (seal.bbox[2] - seal.bbox[0]) * w;
      const rh = (seal.bbox[3] - seal.bbox[1]) * h;
      if (rw <= 0 || rh <= 0) continue;
      ctx.fillRect(rx, ry, rw, rh);
      ctx.strokeRect(rx, ry, rw, rh);
    }
    ctx.restore();
  }
}

function drawAllBoxes() {
  drawBoxesOnCanvas(canvasA.value, imgAEl.value, "A", previewA.value);
  drawBoxesOnCanvas(canvasB.value, imgBEl.value, "B", previewB.value);
}

watch(
  () => [props.projectId, props.resultId, props.pairId, props.pageA, props.pageB],
  () => {
    void loadVisuals();
  },
  { immediate: true }
);

watch(
  [showBoxes, showSeals, () => props.activeEvidenceId, () => props.evidence, viewMode, activeImageA, curtainImageB],
  () => {
    void nextTick(drawAllBoxes);
  }
);

onMounted(() => {
  window.addEventListener("resize", drawAllBoxes);
  window.addEventListener("keydown", onKeyDown);
});

onBeforeUnmount(() => {
  window.removeEventListener("resize", drawAllBoxes);
  window.removeEventListener("keydown", onKeyDown);
  if (blinkTimer !== null) window.clearInterval(blinkTimer);
});
</script>

<template>
  <section class="lightbox-shell">
    <!-- Top Optical Toolbar -->
    <div class="lightbox-bar">
      <SegmentedControl
        :model-value="viewMode"
        :options="modeOptions"
        size="sm"
        aria-label="视觉比对模式"
        @update:model-value="(v) => (viewMode = v as VisualMode)"
      />

      <!-- Page Controls (Arbitrary A / B page selection) -->
      <div v-if="maxA > 1 || maxB > 1" class="page-nav">
        <button
          type="button"
          class="btn sm icon-only ghost"
          :disabled="pageA <= 1 && pageB <= 1"
          title="上一页"
          @click="stepPage('both', -1)"
        >
          <SfIcon name="chevron-left" :size="13" />
        </button>

        <label class="page-select-wrap" for="visual-page-a">
          <span class="muted">A</span>
          <select
            id="visual-page-a"
            name="visual_page_a"
            :value="pageA"
            class="page-select tabular"
            aria-label="A 侧页码"
            @change="emit('update:pageA', Number(($event.target as HTMLSelectElement).value))"
          >
            <option v-for="n in maxA" :key="n" :value="n">P{{ n }}</option>
          </select>
        </label>

        <button
          type="button"
          class="btn sm icon-only ghost"
          :aria-pressed="lockPages"
          :title="lockPages ? '页码同步翻页' : 'A/B 独立翻页'"
          @click="lockPages = !lockPages"
        >
          <SfIcon name="link" :size="12" />
        </button>

        <label class="page-select-wrap" for="visual-page-b">
          <span class="muted">B</span>
          <select
            id="visual-page-b"
            name="visual_page_b"
            :value="pageB"
            class="page-select tabular"
            aria-label="B 侧页码"
            @change="emit('update:pageB', Number(($event.target as HTMLSelectElement).value))"
          >
            <option v-for="n in maxB" :key="n" :value="n">P{{ n }}</option>
          </select>
        </label>

        <button
          type="button"
          class="btn sm icon-only ghost"
          :disabled="pageA >= maxA && pageB >= maxB"
          title="下一页"
          @click="stepPage('both', 1)"
        >
          <SfIcon name="chevron-right" :size="13" />
        </button>

        <span v-if="pageA !== pageB" class="pill accent tabular">
          对齐偏移 A:{{ pageA }} ↔ B:{{ pageB }}
        </span>
      </div>

      <!-- Zoom & Overlay Controls -->
      <div class="row" style="gap: 6px; margin-left: auto">
        <div class="zoom-group" v-if="curtainEnabled || viewMode === 'overlay'">
          <button
            type="button"
            class="btn sm icon-only ghost"
            title="缩小"
            @click="setZoom(zoom / 1.25)"
          >
            <SfIcon name="zoom-out" :size="13" />
          </button>
          <button type="button" class="btn sm ghost tabular" @click="resetView">
            {{ Math.round(zoom * 100) }}%
          </button>
          <button
            type="button"
            class="btn sm icon-only ghost"
            title="放大"
            @click="setZoom(zoom * 1.25)"
          >
            <SfIcon name="zoom-in" :size="13" />
          </button>
        </div>

        <label class="toggle-pill" for="visual-show-boxes">
          <input id="visual-show-boxes" name="visual_show_boxes" v-model="showBoxes" type="checkbox" />
          <span>定位框</span>
        </label>
        <label v-if="hasAnySeals" class="toggle-pill" for="visual-show-seals">
          <input id="visual-show-seals" name="visual_show_seals" v-model="showSeals" type="checkbox" />
          <span>印章框 ({{ sealCountA }}/{{ sealCountB }})</span>
        </label>
      </div>
    </div>

    <!-- Per-side 原图 / 识别底图 / 隐藏全部批注 switchers -->
    <div v-if="hasViewControlsA || hasViewControlsB" class="sub-bar">
      <div v-if="hasViewControlsA" class="row" role="group" aria-label="A 侧底图">
        <span class="muted">A 侧底图</span>
        <button type="button" class="btn sm" :aria-pressed="pageViewA === 'original'" @click="pageViewA = 'original'">
          原图
        </button>
        <button
          v-if="previewA && previewA.ocr_hidden_seals"
          type="button"
          class="btn sm"
          :aria-pressed="pageViewA === 'ocr'"
          @click="pageViewA = 'ocr'"
        >
          识别底图（藏 {{ previewA.ocr_hidden_seals }} 章）
        </button>
        <button
          v-if="canPlainA"
          type="button"
          class="btn sm"
          :aria-pressed="pageViewA === 'plain'"
          @click="pageViewA = 'plain'"
        >
          隐藏全部批注
        </button>
      </div>

      <div v-if="hasViewControlsB" class="row" role="group" aria-label="B 侧底图">
        <span class="muted">B 侧底图</span>
        <button type="button" class="btn sm" :aria-pressed="pageViewB === 'original'" @click="pageViewB = 'original'">
          原图
        </button>
        <button
          v-if="previewB && previewB.ocr_hidden_seals"
          type="button"
          class="btn sm"
          :aria-pressed="pageViewB === 'ocr'"
          @click="pageViewB = 'ocr'"
        >
          识别底图（藏 {{ previewB.ocr_hidden_seals }} 章）
        </button>
        <button
          v-if="canPlainB"
          type="button"
          class="btn sm"
          :aria-pressed="pageViewB === 'plain'"
          @click="pageViewB = 'plain'"
        >
          隐藏全部批注
        </button>
      </div>
    </div>

    <!-- Telemetry & Status Strip -->
    <div v-if="visualOverlay || visualUnavailableReason || viewErrorA || viewErrorB" class="telemetry-bar">
      <span v-if="visualOverlay" class="pill mod tabular">
        变化像素 {{ visualOverlay.changed_pixels.toLocaleString() }} ({{
          (visualOverlay.changed_ratio * 100).toFixed(3)
        }}%)
      </span>
      <span v-if="isAffineRegistered && registration" class="pill neutral tabular">
        仿射配准 · 重叠 {{ (registration.overlap_ratio * 100).toFixed(1) }}% · 内点
        {{ registration.inliers }}/{{ registration.total_blocks }}
        <template v-if="registration.reprojection_error_px != null">
          · 误差 {{ registration.reprojection_error_px.toFixed(2) }} px
        </template>
        <template v-if="usingAlignedCurtain"> · B 侧已对齐</template>
      </span>
      <span v-if="registration && registration.non_overlap_pixels > 0" class="pill gap tabular">
        未重叠 {{ registration.non_overlap_pixels }} px（琥珀色标示）
      </span>
      <span v-if="visualUnavailableReason" class="muted">{{ visualUnavailableReason }}</span>
      <span v-if="viewErrorA" style="color: var(--diff-del-ink)">A 侧：{{ viewErrorA }}</span>
      <span v-if="viewErrorB" style="color: var(--diff-del-ink)">B 侧：{{ viewErrorB }}</span>

      <!-- Blink Controls -->
      <div v-if="viewMode === 'blink'" class="row" style="margin-left: auto">
        <span class="pill accent">当前显示：{{ blinkSide === "A" ? "A 侧（旧版）" : "B 侧（新版）" }}</span>
        <button type="button" class="btn sm" @click="blinkSide = blinkSide === 'A' ? 'B' : 'A'">
          切换 <span class="kbd">Space</span>
        </button>
        <button
          type="button"
          class="btn sm"
          :aria-pressed="autoBlink"
          @click="autoBlink = !autoBlink"
        >
          {{ autoBlink ? "停止自动闪烁" : "自动闪烁" }}
        </button>
      </div>
    </div>

    <!-- Main Optical Stage -->
    <div v-if="loading" class="darkroom-loading">
      <div class="skeleton-line" style="width: 240px" />
      <div class="muted">正在载入高分辨率页面与配准工件…</div>
    </div>

    <!-- MODE 1: Direct On-Canvas Draggable Curtain Wipe -->
    <div
      v-else-if="viewMode === 'curtain' && curtainEnabled"
      class="darkroom-viewport"
      :class="{ grabbing: isPanning, zoomable: zoom > 1 }"
      @wheel="onWheelZoom"
      @pointerdown="onCanvasPointerDown"
      @pointermove="onCanvasPointerMove"
      @pointerup="onCanvasPointerUp"
    >
      <div ref="stageEl" class="curtain-stage" :style="transformStyle">
        <img
          v-if="activeImageA"
          ref="imgAEl"
          :src="activeImageA"
          alt="A 侧页面"
          class="stage-img"
          draggable="false"
          @load="drawAllBoxes"
        />
        <canvas ref="canvasA" class="bbox-canvas" />

        <div
          class="curtain-top-layer"
          :style="{ clipPath: `inset(0 0 0 ${wipePercent}%)` }"
        >
          <img
            v-if="curtainImageB"
            ref="imgBEl"
            :src="curtainImageB"
            alt="B 侧页面"
            class="stage-img"
            draggable="false"
            @load="drawAllBoxes"
          />
          <canvas ref="canvasB" class="bbox-canvas" />
        </div>

        <!-- Draggable Vertical Divider + Apple Circular Grip -->
        <div
          class="curtain-handle-line"
          :style="{ left: `${wipePercent}%` }"
          role="slider"
          aria-label="左右拖动卷帘对比"
          :aria-valuenow="Math.round(wipePercent)"
          aria-valuemin="0"
          aria-valuemax="100"
          @pointerdown="startCurtainDrag"
          @pointerup="stopCurtainDrag"
        >
          <div class="curtain-grip">
            <SfIcon name="chevron-left" :size="11" />
            <SfIcon name="chevron-right" :size="11" />
          </div>
        </div>

        <span class="corner-tag left">A 旧版 · {{ Math.round(wipePercent) }}%</span>
        <span class="corner-tag right">B 新版</span>
      </div>
    </div>

    <!-- MODE 2: Persisted Pixel Diff Overlay -->
    <div
      v-else-if="viewMode === 'overlay' && visualOverlay"
      class="darkroom-viewport"
      :class="{ grabbing: isPanning, zoomable: zoom > 1 }"
      @wheel="onWheelZoom"
      @pointerdown="onCanvasPointerDown"
      @pointermove="onCanvasPointerMove"
      @pointerup="onCanvasPointerUp"
    >
      <div class="curtain-stage" :style="transformStyle">
        <img
          :src="visualOverlay.overlay_data_uri"
          alt="像素差异叠图"
          class="stage-img"
          draggable="false"
        />
      </div>
    </div>

    <!-- MODE 3: Blink Comparison -->
    <div
      v-else-if="viewMode === 'blink' && curtainEnabled"
      class="darkroom-viewport"
      :class="{ grabbing: isPanning, zoomable: zoom > 1 }"
      @wheel="onWheelZoom"
      @pointerdown="onCanvasPointerDown"
      @pointermove="onCanvasPointerMove"
      @pointerup="onCanvasPointerUp"
    >
      <div class="curtain-stage" :style="transformStyle">
        <img
          :src="blinkSide === 'A' ? activeImageA : curtainImageB"
          :alt="blinkSide === 'A' ? 'A 侧原图' : 'B 侧原图'"
          class="stage-img"
          draggable="false"
        />
        <span class="corner-tag left">{{ blinkSide === "A" ? "A · 旧版" : "B · 新版" }}</span>
      </div>
    </div>

    <!-- MODE 4: Side-by-Side Linked Zoom/Pan or Text Fallback -->
    <div v-else class="side-split">
      <div class="side-card">
        <div class="side-head">
          <span class="pill neutral">A · 第 {{ pageA }} 页</span>
          <span class="muted">{{ previewA?.display_name || inputAId }}</span>
        </div>
        <div
          v-if="activeImageA"
          class="side-viewport"
          @wheel="onWheelZoom"
          @pointerdown="onCanvasPointerDown"
          @pointermove="onCanvasPointerMove"
          @pointerup="onCanvasPointerUp"
        >
          <div class="curtain-stage" :style="transformStyle">
            <img ref="imgAEl" :src="activeImageA" class="stage-img" draggable="false" @load="drawAllBoxes" />
            <canvas ref="canvasA" class="bbox-canvas" />
          </div>
        </div>
        <pre v-else class="side-text">{{ previewA?.text || "(无可展示文本)" }}</pre>
      </div>

      <div class="side-card">
        <div class="side-head">
          <span class="pill accent">B · 第 {{ pageB }} 页</span>
          <span class="muted">{{ previewB?.display_name || inputBId }}</span>
        </div>
        <div
          v-if="activeImageB"
          class="side-viewport"
          @wheel="onWheelZoom"
          @pointerdown="onCanvasPointerDown"
          @pointermove="onCanvasPointerMove"
          @pointerup="onCanvasPointerUp"
        >
          <div class="curtain-stage" :style="transformStyle">
            <img ref="imgBEl" :src="activeImageB" class="stage-img" draggable="false" @load="drawAllBoxes" />
            <canvas ref="canvasB" class="bbox-canvas" />
          </div>
        </div>
        <pre v-else class="side-text">{{ previewB?.text || "(无可展示文本)" }}</pre>
      </div>
    </div>

    <!-- Independent MinerU Seal Text Disclosures -->
    <div v-if="hasAnySeals" class="seal-footer split-2">
      <details v-if="sealCountA" class="seal-box">
        <summary>A 侧印章 {{ sealCountA }} 处 · 未计入正文与关键字段</summary>
        <pre v-for="(seal, i) in previewA?.seal_blocks" :key="i">{{ i + 1 }}. {{ seal.text || "未读出文字" }}</pre>
      </details>
      <div v-else />
      <details v-if="sealCountB" class="seal-box">
        <summary>B 侧印章 {{ sealCountB }} 处 · 未计入正文与关键字段</summary>
        <pre v-for="(seal, i) in previewB?.seal_blocks" :key="i">{{ i + 1 }}. {{ seal.text || "未读出文字" }}</pre>
      </details>
    </div>
  </section>
</template>

<style scoped>
.lightbox-shell {
  background: var(--bg-surface);
  border: 1px solid var(--border-hairline);
  border-radius: var(--radius-lg);
  box-shadow: var(--shadow-sm);
  overflow: hidden;
  display: flex;
  flex-direction: column;
}

.lightbox-bar {
  padding: 10px 14px;
  border-bottom: 1px solid var(--border-hairline);
  background: var(--bg-well-subtle);
  display: flex;
  align-items: center;
  gap: 10px;
  flex-wrap: wrap;
}

.page-nav {
  display: inline-flex;
  align-items: center;
  gap: 4px;
  padding: 2px 6px;
  border-radius: 9px;
  background: var(--bg-surface);
  border: 1px solid var(--border-hairline);
}

.page-select-wrap {
  display: inline-flex;
  align-items: center;
  gap: 4px;
  font-size: 12px;
}

.page-select {
  border: none;
  background: transparent;
  color: var(--ink-primary);
  font-weight: 600;
  font-size: 12px;
  cursor: pointer;
}

.zoom-group {
  display: inline-flex;
  align-items: center;
  border-radius: 8px;
  background: var(--bg-surface);
  border: 1px solid var(--border-hairline);
  padding: 1px;
}

.toggle-pill {
  display: inline-flex;
  align-items: center;
  gap: 5px;
  font-size: 12px;
  color: var(--ink-secondary);
  padding: 4px 9px;
  border-radius: 999px;
  background: var(--bg-surface);
  border: 1px solid var(--border-hairline);
  cursor: pointer;
}

.sub-bar,
.telemetry-bar {
  padding: 8px 14px;
  border-bottom: 1px solid var(--border-subtle);
  background: var(--bg-surface);
  display: flex;
  align-items: center;
  gap: 10px;
  flex-wrap: wrap;
  font-size: 12.5px;
}

.darkroom-loading {
  height: 460px;
  background: var(--bg-darkroom);
  color: var(--ink-on-darkroom);
  display: flex;
  flex-direction: column;
  align-items: center;
  justify-content: center;
  gap: 12px;
}

.darkroom-viewport {
  height: 62vh;
  min-height: 440px;
  background: var(--bg-darkroom);
  position: relative;
  overflow: hidden;
  display: flex;
  align-items: center;
  justify-content: center;
  user-select: none;
  touch-action: none;
}

.darkroom-viewport.zoomable {
  cursor: grab;
}

.darkroom-viewport.grabbing {
  cursor: grabbing;
}

.curtain-stage {
  position: relative;
  display: inline-block;
  line-height: 0;
  box-shadow: 0 12px 36px rgba(0, 0, 0, 0.45);
  border-radius: 4px;
  overflow: hidden;
  background: #ffffff;
}

.stage-img {
  display: block;
  max-width: 82vw;
  max-height: 56vh;
  width: auto;
  height: auto;
}

.curtain-top-layer {
  position: absolute;
  top: 0;
  right: 0;
  bottom: 0;
  left: 0;
  pointer-events: none;
}

.curtain-handle-line {
  position: absolute;
  top: 0;
  bottom: 0;
  width: 24px;
  margin-left: -12px;
  cursor: ew-resize;
  z-index: 10;
  display: flex;
  align-items: center;
  justify-content: center;
}

.curtain-handle-line::before {
  content: "";
  position: absolute;
  top: 0;
  bottom: 0;
  left: 50%;
  width: 2px;
  margin-left: -1px;
  background: #ffffff;
  box-shadow: 0 0 0 1px rgba(0, 0, 0, 0.35), 0 0 8px rgba(0, 0, 0, 0.4);
}

.curtain-grip {
  position: relative;
  width: 30px;
  height: 30px;
  border-radius: 999px;
  background: rgba(255, 255, 255, 0.94);
  color: #1d1d1f;
  box-shadow: 0 2px 10px rgba(0, 0, 0, 0.32);
  display: flex;
  align-items: center;
  justify-content: center;
  gap: 0;
}

.corner-tag {
  position: absolute;
  top: 10px;
  padding: 3px 9px;
  border-radius: 999px;
  font-size: 11px;
  font-weight: 600;
  line-height: 1.4;
  background: rgba(20, 20, 22, 0.72);
  color: #ffffff;
  pointer-events: none;
}

.corner-tag.left {
  left: 10px;
}

.corner-tag.right {
  right: 10px;
}

.bbox-canvas {
  position: absolute;
  top: 0;
  right: 0;
  bottom: 0;
  left: 0;
  width: 100%;
  height: 100%;
  pointer-events: none;
}

.side-split {
  display: grid;
  grid-template-columns: minmax(0, 1fr) minmax(0, 1fr);
  gap: 1px;
  background: var(--border-hairline);
}

.side-card {
  background: var(--bg-surface);
  display: flex;
  flex-direction: column;
  min-width: 0;
}

.side-head {
  padding: 8px 12px;
  border-bottom: 1px solid var(--border-subtle);
  display: flex;
  align-items: center;
  gap: 8px;
}

.side-viewport {
  height: 54vh;
  min-height: 360px;
  background: var(--bg-darkroom);
  overflow: hidden;
  display: flex;
  align-items: center;
  justify-content: center;
  touch-action: none;
}

.side-viewport .stage-img {
  max-width: 42vw;
  max-height: 50vh;
}

.side-text {
  margin: 0;
  padding: 14px;
  white-space: pre-wrap;
  word-break: break-word;
  font-family: var(--font-mono);
  font-size: 12.5px;
  max-height: 440px;
  overflow: auto;
  color: var(--ink-primary);
}

.seal-footer {
  padding: 12px 14px;
  border-top: 1px solid var(--border-hairline);
  background: var(--bg-well-subtle);
}

.seal-box {
  border: 1px solid var(--border-hairline);
  border-radius: var(--radius-sm);
  background: var(--bg-surface);
  padding: 8px 12px;
}

.seal-box summary {
  cursor: pointer;
  color: var(--gap-ink);
  font-weight: 600;
  font-size: 12.5px;
}

.seal-box pre {
  margin: 6px 0 0;
  white-space: pre-wrap;
  font-family: var(--font-mono);
  font-size: 12px;
}

@media (max-width: 900px) {
  .side-split {
    grid-template-columns: minmax(0, 1fr);
  }
}
</style>
