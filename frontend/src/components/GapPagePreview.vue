<script setup lang="ts">
import { computed, ref, watch } from "vue";
import { api } from "../api/client";
import type { AnnotationGroups } from "../gaps";
import type { PdfAnnotation, UnitPreviewResponse } from "../types/api";
import SfIcon from "./ui/SfIcon.vue";

const props = defineProps<{
  projectId: string;
  resultId: string;
  inputId: string;
  pages: number[];
  layout: AnnotationGroups;
  match: AnnotationGroups;
  reason: string;
  description: string;
}>();
defineEmits<{ (e: "close"): void }>();

type View = "all" | "layout" | "match";
const view = ref<View>("all");
const within = ref<Exclude<View, "all"> | null>(null);
const page = ref(props.pages[0]);
const visiblePages = computed(() => {
  if (within.value) return props[within.value].members.get(page.value) ?? props.pages;
  return view.value === "all" ? props.pages : props[view.value].representatives;
});
const index = computed(() => visiblePages.value.indexOf(page.value));
const sameLayout = computed(() => props.layout.members.get(page.value));
const sameMatch = computed(() => props.match.members.get(page.value));
const appearances = computed(
  () => new Set(sameLayout.value?.map((n) => props.match.members.get(n)?.[0] ?? n)).size
);

function switchView(next: View) {
  const returning = within.value && view.value === next;
  within.value = null;
  view.value = next;
  if (next === "all") return;
  const groups = props[next];
  page.value = returning
    ? groups.members.get(page.value)?.[0] ?? page.value
    : groups.representatives[0];
}

const preview = ref<UnitPreviewResponse | null>(null);
const error = ref("");
const showBoxes = ref(true);
const pageView = ref<"original" | "ocr" | "plain">("original");
const alternateImage = ref("");
const viewError = ref("");
const image = computed(() =>
  pageView.value === "original" ? preview.value?.image_data_uri : alternateImage.value
);
const canCompareAll = computed(
  () =>
    preview.value?.annotation_pixels_changed &&
    (preview.value.pdf_annotations?.length ?? 0) > (preview.value.ocr_hidden_seals ?? 0)
);
const reasons: Record<PdfAnnotation["kind"], string> = {
  signature: "MINERU_PDF_SIGNATURE_REVIEW",
  stamp: "MINERU_PDF_STAMP_REVIEW",
  form: "MINERU_PDF_FORM_REVIEW",
  annotation: "MINERU_PDF_ANNOTATION_REVIEW",
  unknown: "MINERU_PDF_ANNOTATION_REVIEW",
  link: "MINERU_PDF_LINK_REVIEW",
};
const marks = computed(() =>
  props.reason.startsWith("MINERU_SEAL_")
    ? preview.value?.seal_blocks ?? []
    : (preview.value?.pdf_annotations ?? []).filter((item) => reasons[item.kind] === props.reason)
);
const boxes = computed(() =>
  marks.value.flatMap(({ bbox }) => {
    if (!bbox) return [];
    const [x, y, right, bottom] = bbox;
    return [
      {
        left: `${x * 100}%`,
        top: `${y * 100}%`,
        width: `${(right - x) * 100}%`,
        height: `${(bottom - y) * 100}%`,
      },
    ];
  })
);

watch(
  page,
  async (value, _, onCleanup) => {
    let active = true;
    onCleanup(() => {
      active = false;
    });
    preview.value = null;
    pageView.value = "original";
    error.value = "";
    try {
      const data = await api.getUnitPreview(props.projectId, props.resultId, props.inputId, value);
      if (active) preview.value = data;
    } catch (err) {
      if (active) error.value = err instanceof Error ? err.message : "无法加载原页";
    }
  },
  { immediate: true }
);

watch([pageView, preview], async ([mode, original], _, onCleanup) => {
  viewError.value = "";
  alternateImage.value = "";
  if (mode === "original" || !original) return;
  let active = true;
  onCleanup(() => {
    active = false;
  });
  try {
    const data = await api.getUnitPreview(
      props.projectId,
      props.resultId,
      props.inputId,
      page.value,
      mode
    );
    if (data.view !== mode || !data.image_data_uri) throw new Error("底图不可用");
    if (active) alternateImage.value = data.image_data_uri;
  } catch (err) {
    if (active) viewError.value = err instanceof Error ? err.message : "无法加载底图";
  }
});
</script>

<template>
  <section class="gap-preview" aria-label="待核原页">
    <div v-if="layout.count" class="filters">
      <div class="row" role="group" aria-label="复核范围">
        <strong>复核范围</strong>
        <button type="button" class="btn sm" :aria-pressed="view === 'all'" @click="switchView('all')">
          全部 {{ pages.length }} 页
        </button>
        <button type="button" class="btn sm" :aria-pressed="view === 'layout'" @click="switchView('layout')">
          按位置选看 {{ layout.representatives.length }} 页
        </button>
        <button
          v-if="match.count"
          type="button"
          class="btn sm"
          :aria-pressed="view === 'match'"
          @click="switchView('match')"
        >
          按画面选看 {{ match.representatives.length }} 页
        </button>
      </div>
      <p class="muted" style="margin: 6px 0 0">
        {{
          view === "match"
            ? "位置相同，且显示和隐藏批注时框内画面分别一致，才选一页代表。"
            : "位置相同的批注，外观和下方文字仍可能不同。"
        }}
        全部 {{ pages.length }} 页仍待核。
      </p>
    </div>

    <div class="row toolbar">
      <strong>
        {{ within === "layout" ? "同位置组" : within === "match" ? "框内画面相同" : "待核原页" }}
      </strong>
      <button
        type="button"
        class="btn sm"
        :disabled="index === 0"
        @click="page = visiblePages[index - 1]"
      >
        <SfIcon name="chevron-left" :size="12" />
        <span>上一页</span>
      </button>
      <select id="gap-page-select" name="gap_page" v-model="page" class="select" style="min-height: 28px; font-size: 12px" aria-label="选择待核页">
        <option v-for="n in visiblePages" :key="n" :value="n">第 {{ n }} 页</option>
      </select>
      <button
        type="button"
        class="btn sm"
        :disabled="index === visiblePages.length - 1"
        @click="page = visiblePages[index + 1]"
      >
        <span>下一页</span>
        <SfIcon name="chevron-right" :size="12" />
      </button>
      <span class="muted tabular">{{ index + 1 }} / {{ visiblePages.length }}</span>

      <button v-if="within" type="button" class="btn sm" @click="switchView(view)">
        返回{{ view === "all" ? "全部" : "选看" }}
      </button>
      <template v-else-if="layout.count">
        <button v-if="sameLayout" type="button" class="btn sm" @click="within = 'layout'">
          同位置 {{ sameLayout.length }} 页
        </button>
        <button v-if="sameMatch" type="button" class="btn sm" @click="within = 'match'">
          同画面 {{ sameMatch.length }} 页
        </button>
        <span v-if="!sameLayout" class="pill neutral">单独复核</span>
      </template>
      <span v-if="appearances > 1 && within !== 'match'" class="pill mod" role="status">
        同位置有 {{ appearances }} 种画面
      </span>

      <button type="button" class="btn sm ghost close" @click="$emit('close')">
        <SfIcon name="x" :size="13" />
        <span>收起</span>
      </button>
    </div>

    <p class="note">{{ description }}</p>
    <p v-if="error" class="banner error" style="margin: 10px" role="alert">{{ error }}</p>
    <p v-else-if="!preview" class="muted" style="padding: 16px" role="status">
      正在读取第 {{ page }} 页…
    </p>
    <div v-else class="comparison">
      <div>
        <div class="row caption">
          <strong>{{ preview.display_name }} · 第 {{ page }} 页</strong>
          <div v-if="preview.ocr_hidden_seals || canCompareAll" class="row" role="group" aria-label="页面显示">
            <button type="button" class="btn sm" :aria-pressed="pageView === 'original'" @click="pageView = 'original'">
              原图
            </button>
            <button
              v-if="preview.ocr_hidden_seals"
              type="button"
              class="btn sm"
              :aria-pressed="pageView === 'ocr'"
              @click="pageView = 'ocr'"
            >
              识别底图
            </button>
            <button
              v-if="canCompareAll"
              type="button"
              class="btn sm"
              :aria-pressed="pageView === 'plain'"
              @click="pageView = 'plain'"
            >
              隐藏全部批注
            </button>
          </div>
          <label v-if="boxes.length && preview.image_data_uri" for="gap-show-boxes" class="row-nowrap" style="font-size: 12px; color: var(--accent); cursor: pointer">
            <input id="gap-show-boxes" name="gap_show_boxes" v-model="showBoxes" type="checkbox" />
            <span>{{ reason.startsWith("MINERU_SEAL_") ? "标出本页印章" : "标出本组位置" }}（{{ boxes.length }}）</span>
          </label>
          <span v-if="marks.length > boxes.length" class="muted">
            另有 {{ marks.length - boxes.length }} 处无法定位
          </span>
        </div>

        <p v-if="viewError" class="banner error" style="margin: 10px" role="alert">{{ viewError }}</p>
        <p v-else-if="pageView !== 'original' && !image" class="muted" style="padding: 14px" role="status">
          正在读取底图…
        </p>
        <div v-else-if="image" class="original">
          <img
            :src="image"
            :alt="'第 ' + page + ' 页' + ({ original: '原图', ocr: '识别底图', plain: '无批注底图' })[pageView]"
          />
          <template v-if="showBoxes">
            <span v-for="(style, i) in boxes" :key="i" class="mark" :style="style" />
          </template>
        </div>
        <p v-else class="muted" style="padding: 14px">缺少原页图像，请打开原文件核对。</p>
      </div>

      <div class="reading">
        <strong class="row caption">提取文字</strong>
        <pre>{{ preview.text || "本页未提取到文字" }}</pre>
        <details v-if="preview.seal_blocks && preview.seal_blocks.length" class="seals">
          <summary>印章 {{ preview.seal_blocks.length }} 处 · 未计入正文与关键字段</summary>
          <pre v-for="(seal, i) in preview.seal_blocks" :key="i">{{ i + 1 }}. {{ seal.text || "未读出文字" }}</pre>
        </details>
      </div>
    </div>
  </section>
</template>

<style scoped>
.gap-preview {
  border: 1px solid var(--border-hairline);
  border-radius: var(--radius-md);
  overflow: hidden;
  margin-top: 12px;
  background: var(--bg-surface);
}

.filters {
  padding: 10px 14px;
  border-bottom: 1px solid var(--border-subtle);
  background: var(--bg-well-subtle);
}

.toolbar {
  padding: 10px 14px;
  background: var(--bg-well-subtle);
  border-bottom: 1px solid var(--border-subtle);
}

.close {
  margin-left: auto;
}

.note {
  margin: 0;
  padding: 8px 14px;
  font-size: 12.5px;
  color: var(--gap-ink);
  background: var(--gap-bg);
  border-bottom: 1px solid var(--gap-border);
}

.comparison {
  display: grid;
  grid-template-columns: minmax(0, 3fr) minmax(0, 2fr);
}

.comparison > div {
  max-height: 68vh;
  overflow: auto;
}

.caption {
  position: sticky;
  top: 0;
  z-index: 2;
  padding: 10px 14px;
  background: var(--bg-surface);
  border-bottom: 1px solid var(--border-subtle);
  font-size: 12.5px;
}

.original {
  position: relative;
  background: #ffffff;
}

.original img {
  width: 100%;
  display: block;
}

.mark {
  position: absolute;
  outline: 2px dashed var(--accent);
  background: rgba(0, 113, 227, 0.08);
  pointer-events: none;
}

.reading {
  border-left: 1px solid var(--border-hairline);
  background: var(--bg-well-subtle);
}

.seals {
  border-top: 1px solid var(--border-hairline);
}

.seals summary {
  padding: 10px 14px;
  color: var(--accent);
  cursor: pointer;
  font-weight: 600;
  font-size: 12.5px;
}

pre {
  margin: 0;
  padding: 14px;
  white-space: pre-wrap;
  overflow-wrap: anywhere;
  font-family: var(--font-mono);
  font-size: 12.5px;
  line-height: 1.7;
  color: var(--ink-primary);
}

@media (max-width: 900px) {
  .comparison {
    grid-template-columns: minmax(0, 1fr);
  }
  .reading {
    border-left: 0;
    border-top: 1px solid var(--border-hairline);
  }
}
</style>
