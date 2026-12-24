<script setup lang="ts">
import { onMounted, ref } from "vue";
import { api } from "../api/client";
import type { CorpusRecord, CorpusVersionRecord, ProjectFileRecord } from "../types/api";
import SfIcon from "./ui/SfIcon.vue";

const props = defineProps<{
  projectId: string | null;
  projectFiles: ProjectFileRecord[];
}>();

const emit = defineEmits<{
  (e: "versions-updated", versions: CorpusVersionRecord[]): void;
}>();

const corpora = ref<CorpusRecord[]>([]);
const selectedCorpusId = ref<string | null>(null);
const versions = ref<CorpusVersionRecord[]>([]);
const newCorpusName = ref("");
const selectedFileIds = ref<string[]>([]);
const licenseRef = ref("INTERNAL_ARCHIVED_2026");
const errorMsg = ref<string | null>(null);
const busy = ref(false);

async function refreshCorpora() {
  errorMsg.value = null;
  try {
    const res = await api.listCorpora();
    corpora.value = res.corpora;
    if (!selectedCorpusId.value && corpora.value.length > 0) {
      selectedCorpusId.value = corpora.value[0].corpus_id;
    }
    await refreshVersions();
  } catch (err) {
    errorMsg.value = err instanceof Error ? err.message : String(err);
  }
}

async function refreshVersions() {
  const allFrozen: CorpusVersionRecord[] = [];
  for (let i = 0; i < corpora.value.length; i += 1) {
    const c = corpora.value[i];
    try {
      const res = await api.listCorpusVersions(c.corpus_id);
      if (c.corpus_id === selectedCorpusId.value) {
        versions.value = res.versions;
      }
      for (let j = 0; j < res.versions.length; j += 1) {
        if (res.versions[j].status === "FROZEN") allFrozen.push(res.versions[j]);
      }
    } catch {
      // ignore inaccessible corpora
    }
  }
  emit("versions-updated", allFrozen);
}

async function createCorpus() {
  if (!newCorpusName.value.trim()) return;
  busy.value = true;
  errorMsg.value = null;
  try {
    const created = await api.createCorpus(newCorpusName.value.trim());
    newCorpusName.value = "";
    selectedCorpusId.value = created.corpus_id;
    await refreshCorpora();
  } catch (err) {
    errorMsg.value = err instanceof Error ? err.message : String(err);
  } finally {
    busy.value = false;
  }
}

async function publishVersion() {
  if (!selectedCorpusId.value || !props.projectId || selectedFileIds.value.length === 0) return;
  busy.value = true;
  errorMsg.value = null;
  try {
    await api.publishCorpusVersion(
      selectedCorpusId.value,
      props.projectId,
      selectedFileIds.value,
      licenseRef.value.trim() || "INTERNAL_ARCHIVED"
    );
    selectedFileIds.value = [];
    await refreshVersions();
  } catch (err) {
    errorMsg.value = err instanceof Error ? err.message : String(err);
  } finally {
    busy.value = false;
  }
}

async function revokeVersion(cvId: string) {
  if (!selectedCorpusId.value) return;
  busy.value = true;
  errorMsg.value = null;
  try {
    await api.revokeCorpusVersion(selectedCorpusId.value, cvId);
    await refreshVersions();
  } catch (err) {
    errorMsg.value = err instanceof Error ? err.message : String(err);
  } finally {
    busy.value = false;
  }
}

onMounted(refreshCorpora);
</script>

<template>
  <div style="display: flex; flex-direction: column; gap: 18px">
    <div class="page-header">
      <div>
        <h1 class="page-title">常驻历史库</h1>
        <p class="page-subtitle">
          独立授权域与保留期隔离；版本发布后不可修改，撤销后立即阻断新检索及历史结果访问
        </p>
      </div>
      <button type="button" class="btn" @click="refreshCorpora">
        <SfIcon name="refresh" :size="14" />
        <span>刷新库列表</span>
      </button>
    </div>

    <div v-if="errorMsg" class="banner error" role="alert">
      <SfIcon name="alert" :size="16" />
      <span>{{ errorMsg }}</span>
    </div>

    <section class="surface">
      <div class="section-head">
        <h2 class="section-title">管理与选择历史库</h2>
      </div>
      <div class="row" style="margin-bottom: 14px">
        <input
          id="new-corpus-name"
          name="new_corpus_name"
          v-model="newCorpusName"
          class="input"
          style="min-width: 260px"
          placeholder="新建历史库名称，如 2026 年度标书归档库"
          @keyup.enter="createCorpus"
        />
        <button
          type="button"
          class="btn primary"
          :disabled="busy || !newCorpusName.trim()"
          @click="createCorpus"
        >
          <SfIcon name="plus" :size="14" />
          <span>创建隔离历史库</span>
        </button>
      </div>

      <div class="row">
        <label class="muted" for="corpus-select">当前查看</label>
        <select
          id="corpus-select"
          v-model="selectedCorpusId"
          class="select"
          style="min-width: 260px"
          @change="refreshVersions"
        >
          <option v-if="!corpora.length" :value="null">暂无历史库</option>
          <option v-for="c in corpora" :key="c.corpus_id" :value="c.corpus_id">
            {{ c.name }} ({{ c.corpus_id.slice(0, 10) }})
          </option>
        </select>
      </div>
    </section>

    <section v-if="selectedCorpusId && projectId" class="surface">
      <div class="section-head">
        <h2 class="section-title">从当前工作区发布冻结版本</h2>
        <div class="row">
          <input
            id="corpus-license-ref"
            name="corpus_license_ref"
            v-model="licenseRef"
            class="input mono"
            style="width: 210px; font-size: 12px"
            placeholder="来源许可凭证"
          />
          <button
            type="button"
            class="btn primary"
            :disabled="busy || selectedFileIds.length === 0"
            @click="publishVersion"
          >
            <SfIcon name="lock" :size="13" />
            <span>发布冻结版本（已选 {{ selectedFileIds.length }} 份）</span>
          </button>
        </div>
      </div>

      <div v-if="projectFiles.length" class="file-check-grid">
        <label
          v-for="f in projectFiles"
          :key="f.project_file_id"
          class="file-check-pill"
          :class="{ checked: selectedFileIds.indexOf(f.project_file_id) !== -1 }"
        >
          <input
            :id="'corpus-file-' + f.project_file_id"
            :name="'corpus_file_' + f.project_file_id"
            v-model="selectedFileIds"
            type="checkbox"
            :value="f.project_file_id"
          />
          <span>{{ f.display_name }}</span>
        </label>
      </div>
      <p v-else class="muted" style="margin: 0">当前工作区暂无可归档文件。</p>
    </section>

    <section class="surface">
      <div class="section-head">
        <h2 class="section-title">已发布版本清单</h2>
        <span class="muted tabular">{{ versions.length }} 个版本</span>
      </div>

      <div v-if="versions.length" style="overflow-x: auto">
        <table class="apple-table">
          <thead>
            <tr>
              <th>版本 ID</th>
              <th>版本号</th>
              <th>状态</th>
              <th>清单摘要 (SHA-256)</th>
              <th style="width: 110px; text-align: right">操作</th>
            </tr>
          </thead>
          <tbody>
            <tr v-for="v in versions" :key="v.corpus_version_id">
              <td class="mono" style="font-size: 12px">{{ v.corpus_version_id }}</td>
              <td class="tabular" style="font-weight: 600">v{{ v.version_number }}</td>
              <td>
                <span class="pill" :class="v.status === 'FROZEN' ? 'add' : 'del'">
                  {{ v.status === "FROZEN" ? "已冻结可用" : "已撤销" }}
                </span>
              </td>
              <td class="mono muted" style="font-size: 12px">{{ v.manifest_digest.slice(0, 16) }}…</td>
              <td style="text-align: right">
                <button
                  v-if="v.status === 'FROZEN'"
                  type="button"
                  class="btn sm danger"
                  :disabled="busy"
                  @click="revokeVersion(v.corpus_version_id)"
                >
                  撤销授权
                </button>
                <span v-else class="muted">已失效</span>
              </td>
            </tr>
          </tbody>
        </table>
      </div>
      <div v-else class="empty-state" style="padding: 32px 16px">
        <div class="muted">所选历史库尚无已发布版本。</div>
      </div>
    </section>
  </div>
</template>

<style scoped>
.file-check-grid {
  display: flex;
  flex-wrap: wrap;
  gap: 8px;
}

.file-check-pill {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  padding: 6px 11px;
  border-radius: var(--radius-sm);
  border: 1px solid var(--border-hairline);
  background: var(--bg-well-subtle);
  font-size: 12.5px;
  cursor: pointer;
  transition: border-color 120ms ease, background-color 120ms ease;
}

.file-check-pill.checked {
  border-color: var(--accent);
  background: var(--accent-soft);
  color: var(--accent);
  font-weight: 500;
}
</style>
