import type {
  CapabilitiesResponse,
  CompareMode,
  CorpusRecord,
  CorpusVersionRecord,
  ExportFormat,
  ExportRecordItem,
  ExportRedactionOptions,
  FileRole,
  FolderCompareRules,
  FolderGroup,
  InputThumbnailResponse,
  JobAccepted,
  JobStatusRecord,
  MatrixPairItem,
  PairDocumentResponse,
  PairEvidenceResponse,
  PairTablesResponse,
  PairingResponse,
  ProjectFileRecord,
  ProjectRecord,
  ResultSummary,
  ReviewStatus,
  RuntimeSettingsData,
  RuntimeSettingsResponse,
  SyncDirection,
  SyncManifestFormat,
  UnitPreviewResponse,
  VisualOverlayResponse,
} from "../types/api";

export class ApiClientError extends Error {
  status: number;
  code: string;

  constructor(status: number, code: string, message: string) {
    super(message);
    this.status = status;
    this.code = code;
  }
}

async function requestJson<T>(path: string, init?: RequestInit): Promise<T> {
  const res = await fetch(path, init);
  if (!res.ok) {
    let code = `HTTP_${res.status}`;
    let msg = res.statusText;
    try {
      const errBody = await res.json();
      if (errBody && errBody.detail && errBody.detail.code) code = errBody.detail.code;
      if (errBody && errBody.detail && errBody.detail.message) msg = errBody.detail.message;
      else if (errBody && typeof errBody.detail === "string") msg = errBody.detail;
    } catch {
      // keep raw status text
    }
    throw new ApiClientError(res.status, code, msg);
  }
  if (res.status === 204) {
    return undefined as T;
  }
  return (await res.json()) as T;
}

export const api = {
  getCapabilities(): Promise<CapabilitiesResponse> {
    return requestJson("/api/v1/capabilities");
  },

  getRuntimeSettings(includeHardware = true): Promise<RuntimeSettingsResponse> {
    return requestJson(`/api/v1/settings/runtime?include_hardware=${includeHardware ? "true" : "false"}`);
  },

  updateRuntimeSettings(patch: Partial<RuntimeSettingsData>): Promise<RuntimeSettingsResponse> {
    return requestJson("/api/v1/settings/runtime", {
      method: "PUT",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(patch),
    });
  },

  probeRuntimeSettings(patch: Partial<RuntimeSettingsData>): Promise<RuntimeSettingsResponse> {
    return requestJson("/api/v1/settings/runtime/probe", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(patch),
    });
  },

  listProjects(): Promise<{ projects: ProjectRecord[] }> {
    return requestJson("/api/v1/projects");
  },

  createProject(name: string, description = ""): Promise<ProjectRecord> {
    return requestJson("/api/v1/projects", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ name, description }),
    });
  },

  listProjectFiles(projectId: string): Promise<{ project_id: string; files: ProjectFileRecord[] }> {
    return requestJson(`/api/v1/projects/${projectId}/files`);
  },

  async uploadFileChunked(
    projectId: string,
    file: File,
    opts: { role: FileRole; folderGroup: FolderGroup; relpath?: string }
  ): Promise<ProjectFileRecord> {
    const chunkSize = 5 * 1024 * 1024;
    const relpath =
      opts.relpath || (file.webkitRelativePath ? file.webkitRelativePath : file.name);
    const session = await requestJson<{ upload_id: string; chunk_size: number }>(
      `/api/v1/projects/${projectId}/uploads`,
      {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          filename: file.name,
          original_relpath: relpath,
          total_bytes: file.size,
          chunk_size: chunkSize,
          role: opts.role,
          folder_group: opts.folderGroup,
        }),
      }
    );

    const totalChunks = Math.max(1, Math.ceil(file.size / session.chunk_size));
    for (let idx = 0; idx < totalChunks; idx += 1) {
      const start = idx * session.chunk_size;
      const slice = file.slice(start, Math.min(file.size, start + session.chunk_size));
      const buf = await slice.arrayBuffer();
      await requestJson(
        `/api/v1/projects/${projectId}/uploads/${session.upload_id}/chunks/${idx}`,
        {
          method: "PUT",
          body: buf,
        }
      );
    }

    const done = await requestJson<{
      project_file_id: string;
      blob_id: string;
      sha256: string;
      byte_length: number;
      detected_format: string;
      role: FileRole;
    }>(`/api/v1/projects/${projectId}/uploads/${session.upload_id}/complete`, {
      method: "POST",
    });

    return {
      project_file_id: done.project_file_id,
      blob_id: done.blob_id,
      original_relpath: relpath,
      normalized_relpath: relpath.replace(/\\/g, "/"),
      display_name: file.name,
      role: done.role,
      folder_group: opts.folderGroup,
      detected_format: done.detected_format,
      byte_length: done.byte_length,
      sha256: done.sha256,
    };
  },

  patchProjectFile(
    projectId: string,
    fileId: string,
    patch: { role?: FileRole; folder_group?: FolderGroup }
  ): Promise<unknown> {
    return requestJson(`/api/v1/projects/${projectId}/files/${fileId}`, {
      method: "PATCH",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(patch),
    });
  },

  deleteProjectFile(projectId: string, fileId: string): Promise<void> {
    return requestJson(`/api/v1/projects/${projectId}/files/${fileId}`, {
      method: "DELETE",
    });
  },

  previewPairings(
    projectId: string,
    rules?: Partial<FolderCompareRules>
  ): Promise<PairingResponse> {
    return requestJson(`/api/v1/projects/${projectId}/pairings`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        action: "preview",
        confirmed_pairs: [],
        rules: rules || undefined,
      }),
    });
  },

  confirmPairings(
    projectId: string,
    confirmedPairs: Array<{ old_file_id: string; new_file_id: string }>,
    rules?: Partial<FolderCompareRules>
  ): Promise<PairingResponse> {
    return requestJson(`/api/v1/projects/${projectId}/pairings`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        action: "confirm",
        confirmed_pairs: confirmedPairs,
        rules: rules || undefined,
      }),
    });
  },

  async downloadSyncManifest(
    projectId: string,
    opts: {
      direction: SyncDirection;
      format: SyncManifestFormat;
      confirmedPairs?: Array<{ old_file_id: string; new_file_id: string }>;
      rules?: Partial<FolderCompareRules>;
    }
  ): Promise<void> {
    const res = await fetch(`/api/v1/projects/${projectId}/pairings/sync-manifest`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        direction: opts.direction,
        format: opts.format,
        confirmed_pairs: opts.confirmedPairs || [],
        rules: opts.rules || undefined,
      }),
    });
    if (!res.ok) {
      throw new ApiClientError(res.status, `HTTP_${res.status}`, res.statusText);
    }
    const blob = await res.blob();
    const ext = opts.format === "markdown" ? "md" : opts.format;
    const url = URL.createObjectURL(blob);
    const a = document.createElement("a");
    a.href = url;
    a.download = `VeriDiff_sync_${opts.direction}.${ext}`;
    document.body.appendChild(a);
    a.click();
    document.body.removeChild(a);
    window.setTimeout(() => URL.revokeObjectURL(url), 1000);
  },

  listJobs(projectId: string, limit = 40): Promise<{ project_id: string; jobs: JobStatusRecord[] }> {
    return requestJson(`/api/v1/projects/${projectId}/jobs?limit=${limit}`);
  },

  getJob(projectId: string, jobId: string): Promise<JobStatusRecord> {
    return requestJson(`/api/v1/projects/${projectId}/jobs/${jobId}`);
  },

  createJob(
    projectId: string,
    body: {
      compare_mode: CompareMode;
      profile_id: string;
      profile_version?: number;
      inputs: Array<{
        project_file_id: string;
        role: FileRole;
        scope?: Record<string, unknown>;
        selected_view?: "default" | "original" | "accepted";
      }>;
      required_channels: string[];
      pairing_version?: number | null;
      corpus_version_id?: string | null;
      overrides?: Record<string, unknown>;
      execute_sync?: boolean;
    }
  ): Promise<JobAccepted> {
    return requestJson(`/api/v1/projects/${projectId}/jobs`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        profile_version: 1,
        execute_sync: false,
        ...body,
      }),
    });
  },

  cancelJob(projectId: string, jobId: string): Promise<{ job_id: string; status: string }> {
    return requestJson(`/api/v1/projects/${projectId}/jobs/${jobId}/cancel`, {
      method: "POST",
    });
  },

  resumeJob(
    projectId: string,
    jobId: string,
    executeSync = false
  ): Promise<{ job_id: string; run_epoch: number; result_id: string | null }> {
    return requestJson(
      `/api/v1/projects/${projectId}/jobs/${jobId}/resume?execute_sync=${executeSync ? "true" : "false"}`,
      { method: "POST" }
    );
  },

  getResultSummary(projectId: string, resultId: string): Promise<ResultSummary> {
    return requestJson(`/api/v1/projects/${projectId}/results/${resultId}/summary`);
  },

  getResultMatrix(
    projectId: string,
    resultId: string
  ): Promise<{ result_id: string; result_version: number; pairs: MatrixPairItem[] }> {
    return requestJson(`/api/v1/projects/${projectId}/results/${resultId}/matrix`);
  },

  getPairEvidence(
    projectId: string,
    resultId: string,
    pairId: string
  ): Promise<PairEvidenceResponse> {
    return requestJson(
      `/api/v1/projects/${projectId}/results/${resultId}/pairs/${pairId}/evidence`
    );
  },

  getPairDocument(
    projectId: string,
    resultId: string,
    pairId: string
  ): Promise<PairDocumentResponse> {
    return requestJson(
      `/api/v1/projects/${projectId}/results/${resultId}/pairs/${pairId}/document`
    );
  },

  getPairTables(
    projectId: string,
    resultId: string,
    pairId: string,
    opts?: { alignMode?: "auto" | "sequence" | "key"; keyCol?: number | null }
  ): Promise<PairTablesResponse> {
    const params: string[] = [];
    if (opts && opts.alignMode) params.push(`align_mode=${opts.alignMode}`);
    if (opts && opts.alignMode === "key" && opts.keyCol) params.push(`key_col=${opts.keyCol}`);
    const qs = params.length ? `?${params.join("&")}` : "";
    return requestJson(
      `/api/v1/projects/${projectId}/results/${resultId}/pairs/${pairId}/tables${qs}`
    );
  },

  getInputThumbnail(
    projectId: string,
    resultId: string,
    inputId: string
  ): Promise<InputThumbnailResponse> {
    return requestJson(
      `/api/v1/projects/${projectId}/results/${resultId}/inputs/${inputId}/thumbnail`
    );
  },

  getUnitPreview(
    projectId: string,
    resultId: string,
    inputId: string,
    unitIndex: number,
    view: "original" | "ocr" | "plain" = "original"
  ): Promise<UnitPreviewResponse> {
    const query = view === "original" ? "" : `?view=${view}`;
    return requestJson(
      `/api/v1/projects/${projectId}/results/${resultId}/inputs/${inputId}/units/${unitIndex}/preview${query}`
    );
  },

  getPairVisualOverlay(
    projectId: string,
    resultId: string,
    pairId: string,
    pageA: number,
    pageB: number
  ): Promise<VisualOverlayResponse> {
    return requestJson(
      `/api/v1/projects/${projectId}/results/${resultId}/pairs/${pairId}/visual?page_a=${pageA}&page_b=${pageB}`
    );
  },

  reviewEvidence(
    projectId: string,
    resultId: string,
    evidenceId: string,
    reviewVersion: number,
    reviewStatus: ReviewStatus,
    comment = ""
  ): Promise<unknown> {
    return requestJson(
      `/api/v1/projects/${projectId}/results/${resultId}/evidence/${evidenceId}/review`,
      {
        method: "PATCH",
        headers: {
          "Content-Type": "application/json",
          "If-Match": `"${reviewVersion}"`,
        },
        body: JSON.stringify({ review_status: reviewStatus, comment }),
      }
    );
  },

  listResultExports(
    projectId: string,
    resultId: string
  ): Promise<{ project_id: string; result_id: string; exports: ExportRecordItem[] }> {
    return requestJson(`/api/v1/projects/${projectId}/results/${resultId}/exports`);
  },

  createExport(
    projectId: string,
    resultId: string,
    format: ExportFormat,
    redaction?: Partial<ExportRedactionOptions>
  ): Promise<{
    export_id: string;
    format: ExportFormat;
    status: string;
    review_cutoff_seq: number;
    sha256?: string;
    byte_length?: number;
    download_url: string;
  }> {
    const policy: ExportRedactionOptions = {
      reveal_text: redaction && redaction.reveal_text !== undefined ? redaction.reveal_text : true,
      reveal_images: redaction && redaction.reveal_images !== undefined ? redaction.reveal_images : true,
      reveal_comments: redaction && redaction.reveal_comments !== undefined ? redaction.reveal_comments : true,
      reveal_metadata: redaction && redaction.reveal_metadata !== undefined ? redaction.reveal_metadata : true,
    };
    return requestJson(`/api/v1/projects/${projectId}/results/${resultId}/exports`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        format,
        reveal_text: policy.reveal_text,
        reveal_images: policy.reveal_images,
        reveal_comments: policy.reveal_comments,
        reveal_metadata: policy.reveal_metadata,
      }),
    });
  },

  listCorpora(): Promise<{ corpora: CorpusRecord[] }> {
    return requestJson("/api/v1/corpora");
  },

  createCorpus(name: string, description = ""): Promise<CorpusRecord> {
    return requestJson("/api/v1/corpora", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ name, description }),
    });
  },

  listCorpusVersions(
    corpusId: string
  ): Promise<{ corpus_id: string; versions: CorpusVersionRecord[] }> {
    return requestJson(`/api/v1/corpora/${corpusId}/versions`);
  },

  publishCorpusVersion(
    corpusId: string,
    sourceProjectId: string,
    projectFileIds: string[],
    sourceLicenseRef: string
  ): Promise<CorpusVersionRecord> {
    return requestJson(`/api/v1/corpora/${corpusId}/versions`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        source_project_id: sourceProjectId,
        project_file_ids: projectFileIds,
        source_license_ref: sourceLicenseRef,
      }),
    });
  },

  revokeCorpusVersion(corpusId: string, corpusVersionId: string): Promise<void> {
    return requestJson(`/api/v1/corpora/${corpusId}/versions/${corpusVersionId}`, {
      method: "DELETE",
    });
  },
};
