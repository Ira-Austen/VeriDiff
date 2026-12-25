export type CompareMode =
  | "all_to_all"
  | "one_to_many"
  | "pair_diff"
  | "folder_pair_diff"
  | "corpus_search";

export type FileRole = "reference" | "target" | "exclude";
export type FolderGroup = "old" | "new" | null;
export type ReviewStatus = "PENDING" | "CONFIRMED" | "IGNORED";
export type ExportFormat = "html" | "docx" | "redline_docx" | "json" | "csv";
export type ThemePreference = "system" | "light" | "dark";

export type DeviceMode = "auto" | "cpu" | "gpu";
export type SmallBackend = "auto" | "onnx" | "torch";
export type MineruTier = "auto" | "flash" | "basic" | "standard" | "advanced";
export type SmartTierUpgradeMode = "auto" | "basic" | "standard" | "advanced" | "off";

export interface CapabilityFlag {
  available: boolean;
  reason: string | null;
}

export interface MineruHardwareGpu {
  name: string;
  kind: string;
  unified_memory?: boolean | null;
  dedicated_memory_bytes?: number | null;
  backend?: string | null;
}

export interface MineruHardwareReport {
  available: boolean;
  error?: string | null;
  cpu_count?: number;
  recommended_tiers?: string[];
  configured?: {
    source?: string;
    small_backend?: string;
    onnx_device?: string;
    model_base_dir?: string;
  };
  selection?: {
    small_backend?: string;
    vlm_engine?: string;
  } | null;
  onnx?: {
    status?: string;
    backend?: string | null;
    providers?: string[];
    selected_device?: {
      device?: string | null;
      reason?: string;
      backend?: string | null;
      warning?: string | null;
    } | null;
    error?: string | null;
  };
  torch?: {
    version?: string;
    cuda_build?: string | null;
    selected_device?: {
      device?: string;
      reason?: string;
      warning?: string | null;
    } | null;
  } | null;
  gpus?: MineruHardwareGpu[];
  calibration?: {
    status?: string;
    matches_environment?: boolean | null;
    decision_valid?: boolean | null;
    outputs_match?: boolean | null;
    cpu_elapsed?: number | null;
    gpu_elapsed?: number | null;
    ratio?: number | null;
    threshold?: number | null;
  } | null;
}

export interface MineruCapability extends CapabilityFlag {
  device_mode?: DeviceMode;
  small_backend?: SmallBackend;
  custom_model_dir?: boolean;
  available_tiers?: string[];
  vlm_available?: boolean;
  effective_threads?: { intra_op_threads: number; inter_op_threads: number };
  paths?: Record<string, string>;
  runtime?: Record<string, unknown>;
  hardware?: MineruHardwareReport;
}

export interface CapabilitiesResponse {
  api_version: string;
  app_version: string;
  sqlite_version: string;
  insecure_lan_http: boolean;
  network_mode?: string;
  mineru?: MineruCapability;
  formats: Record<string, CapabilityFlag>;
  channels: Record<string, CapabilityFlag>;
  profiles: string[];
  profile_channels?: Record<string, string[]>;
  limits: Record<string, number>;
}

export interface RuntimeSettingsData {
  models_root: string | null;
  mineru_model_dir: string | null;
  mineru_home_dir: string | null;
  mineru_env_dir: string | null;
  verify_manifest: boolean;
  device_mode: DeviceMode;
  small_backend: SmallBackend;
  intra_op_threads: number;
  inter_op_threads: number;
  worker_idle_timeout_sec: number;
}

export interface RuntimeSettingsResponse {
  settings: RuntimeSettingsData;
  sources: Record<string, string>;
  locked_fields: string[];
  effective_threads: { intra_op_threads: number; inter_op_threads: number };
  effective_cpu_count: number;
  paths: Record<string, string>;
  mineru: MineruCapability;
  extensions: Record<string, CapabilityFlag & { name?: string; channel?: string }>;
  network_mode: string;
  writable: boolean;
}

export interface ProjectRecord {
  project_id: string;
  domain_id: string;
  name: string;
  description: string;
  retention_days: number;
  status: string;
  created_at: string;
}

export interface ProjectFileRecord {
  project_file_id: string;
  blob_id: string;
  original_relpath: string;
  normalized_relpath: string;
  display_name: string;
  role: FileRole;
  folder_group: FolderGroup;
  detected_format: string;
  byte_length: number;
  sha256: string;
  selected_view?: "default" | "original" | "accepted";
  page_scope?: string;
}

export interface FolderCompareRules {
  include_globs: string[];
  exclude_globs: string[];
  include_extensions: string[];
  exclude_extensions: string[];
  min_bytes: number | null;
  max_bytes: number | null;
  ignore_hidden_files: boolean;
  case_insensitive_paths: boolean;
  detect_cross_dir_moves: boolean;
  detect_similar_renames: boolean;
  rename_similarity_threshold: number;
  auto_confirm_exact_moves: boolean;
}

export interface PairingEntry {
  old_file_id: string;
  new_file_id: string;
  old_relpath: string;
  new_relpath: string;
  match_kind: string;
  status: string;
  reason?: string;
  reason_label?: string;
  old_bytes?: number | null;
  new_bytes?: number | null;
  same_content?: boolean;
  move_kind?: "NONE" | "MOVED" | "RENAMED" | "MOVED_AND_RENAMED";
  content_status?: string;
  similarity?: number | null;
}

export interface UnpairedFileEntry {
  project_file_id: string;
  original_relpath: string;
  display_name: string;
  byte_length?: number | null;
}

export interface ExcludedFileEntry {
  project_file_id: string;
  original_relpath: string;
  display_name: string;
  byte_length?: number | null;
  exclude_reason: string;
}

export interface FolderRuleStats {
  total_old: number;
  total_new: number;
  active_old: number;
  active_new: number;
  excluded_old: number;
  excluded_new: number;
  excluded_total: number;
  confirmed_count: number;
  identical_pairs: number;
  modified_pairs: number;
  pending_count: number;
  moved_or_renamed_count: number;
  unpaired_old_count: number;
  unpaired_new_count: number;
}

export interface PairingResponse {
  action: "preview" | "confirm";
  pairing_version?: number;
  confirmed: PairingEntry[];
  pending_pairings: PairingEntry[];
  unpaired_old: UnpairedFileEntry[];
  unpaired_new: UnpairedFileEntry[];
  excluded_old?: ExcludedFileEntry[];
  excluded_new?: ExcludedFileEntry[];
  rule_stats?: FolderRuleStats;
  applied_rules?: FolderCompareRules;
}

export type SyncDirection = "mirror_old_to_new" | "mirror_new_to_old" | "audit_diff_only";
export type SyncManifestFormat = "json" | "csv" | "markdown";

export interface JobAccepted {
  job_id: string;
  status: string;
  run_epoch: number;
  queue_position: number;
  status_url: string;
  result_id: string | null;
}

export interface JobEventRecord {
  event_seq: number;
  stage: string;
  event_type: string;
  data: Record<string, unknown>;
  created_at: string;
}

export interface JobStatusRecord {
  job_id: string;
  project_id?: string;
  compare_mode: CompareMode;
  profile_id: string;
  quality_tier?: string;
  required_channels?: string[];
  status: "QUEUED" | "RUNNING" | "PAUSED" | "CANCELING" | "CANCELED" | "SUCCEEDED" | "FAILED";
  stage: "INVENTORY" | "EXTRACT" | "MATCH" | "ENRICH" | "FINALIZE";
  run_epoch: number;
  result_id: string | null;
  coverage: "COMPLETE" | "PARTIAL" | "NONE" | null;
  outcome: string | null;
  selected_units?: number;
  fully_checked_units?: number;
  completed_units: number;
  total_units?: number | null;
  progress_pct?: number | null;
  eta_seconds?: number | null;
  current_phase?: string | null;
  current_input_name?: string | null;
  phase_detail?: {
    visual_prepared_units?: number;
    upgraded_pages_by_tier?: Record<string, number>;
    current_input_index?: number;
    total_inputs?: number;
    elapsed_seconds?: number;
  } | null;
  total_inputs: number;
  input_names?: string[];
  latest_event?: JobEventRecord | null;
  error_code?: string | null;
  error_message?: string | null;
  created_at: string;
  finished_at?: string | null;
}

export interface GapItem {
  input_id?: string | null;
  page?: number | null;
  channel: string;
  reason: string;
  annotation_layout_page?: number;
  annotation_match_page?: number;
}

export interface SharedGroupItem {
  snippet: string;
  doc_ids: string[];
  df: number;
  idf_weight: number;
}

export interface ResultInputInfo {
  input_id: string;
  display_name: string;
  original_relpath: string;
  detected_format: string;
  role: FileRole;
  unit_count: number;
  has_visual: boolean;
}

export interface VisualIndexStats {
  strategy: string;
  indexed_pages: number;
  total_possible_page_pairs: number;
  candidate_page_pairs: number;
  pruning_ratio: number;
  build_ms: number;
  query_ms: number;
  cluster_count?: number;
}

export interface VisualClusterItem {
  cluster_id: string;
  size: number;
  exact_only: boolean;
  min_similarity: number;
  representative_id: string;
  input_ids: string[];
}

export interface MetadataClueItem {
  clue_type: string;
  label: string;
  field: string;
  value: string;
  confidence: "high" | "medium" | "low" | string;
  doc_ids: string[];
  count: number;
  explanation: string;
}

export interface ResultSummary {
  actual_backend?: {
    ocr_engine?: string;
    tier?: string;
    mineru?: string;
    device?: string;
    small_backend?: string;
    provider?: string;
    adapter?: string;
    intra_op_threads?: number;
    native_fast_path_pages?: number;
    mineru_pages?: number;
    table_upgraded_pages?: number;
    upgraded_pages_by_tier?: Record<string, number>;
    upgrade_warnings?: string[];
  };
  job_id: string;
  result_id: string;
  result_version: number;
  compare_mode?: CompareMode;
  profile_id?: string | null;
  required_channels?: string[];
  retrieval_strategy?: string | null;
  visual_index_stats?: VisualIndexStats | null;
  visual_clusters?: VisualClusterItem[];
  availability: "PRELIMINARY" | "FINAL";
  coverage: "COMPLETE" | "PARTIAL" | "NONE";
  outcome: string;
  selected_units: number;
  fully_checked_units: number;
  gaps: GapItem[];
  unpaired_old: UnpairedFileEntry[];
  unpaired_new: UnpairedFileEntry[];
  pending_pairings: PairingEntry[];
  metadata_clues: MetadataClueItem[];
  input_metadata?: Record<string, Record<string, string>>;
  shared_groups: SharedGroupItem[];
  inputs?: Record<string, ResultInputInfo>;
}

export interface VisualSummaryMetrics {
  exact_matches: number;
  candidate_matches: number;
  diff_pages: number;
  max_similarity: number;
  best_pair: [number, number] | null;
  aligned_pairs: Array<[number, number]>;
  only_in_a: number[];
  only_in_b: number[];
  used_dp_alignment: boolean;
}

export interface TableSummaryMetrics {
  sheets_compared: number;
  sheets_only_a: string[];
  sheets_only_b: string[];
  changed_cells: number;
  formula_only_changes: number;
  added_rows: number;
  deleted_rows: number;
  total_table_events: number;
}

export interface TableCellPayload {
  col: number;
  coord: string;
  value: string;
  formula: string | null;
  number_format: string;
  cache_missing: boolean;
}

export interface TableDiffCell {
  col: number;
  col_letter: string;
  status: "equal" | "mod" | "add" | "del" | "formula_changed";
  a: TableCellPayload | null;
  b: TableCellPayload | null;
  evidence_id: string | null;
}

export interface TableDiffRow {
  row_status: "equal" | "mod" | "add" | "del";
  row_a: number | null;
  row_b: number | null;
  cells: TableDiffCell[];
}

export interface TableSheetDiff {
  sheet_key: string;
  title: string;
  title_a: string | null;
  title_b: string | null;
  status: "equal" | "changed" | "only_a" | "only_b";
  sheet_index_a: number | null;
  sheet_index_b: number | null;
  sheet_state_a: string | null;
  sheet_state_b: string | null;
  key_col: number | null;
  max_col: number;
  col_letters: string[];
  col_headers: string[];
  stats: {
    changed_cells: number;
    formula_only_changes: number;
    added_rows: number;
    deleted_rows: number;
  };
  rows: TableDiffRow[];
}

export interface PairTablesResponse {
  result_id: string;
  pair_id: string;
  side_a_name: string;
  side_b_name: string;
  has_tables: boolean;
  summary: TableSummaryMetrics;
  sheets: TableSheetDiff[];
}

export interface MatrixPairItem {
  pair_id: string;
  input_a_id: string;
  input_b_id: string;
  input_a_name?: string;
  input_b_name?: string;
  input_a_relpath?: string;
  input_b_relpath?: string;
  input_a_format?: string;
  input_b_format?: string;
  input_a_units?: number;
  input_b_units?: number;
  evidence_count?: number;
  is_undirected: boolean;
  coverage: "COMPLETE" | "PARTIAL" | "NONE";
  outcome: string;
  selected_units: number;
  fully_checked_units: number;
  metrics: Record<string, unknown> & {
    visual_summary?: VisualSummaryMetrics;
    table_summary?: TableSummaryMetrics;
    after_deduction?: Record<string, number>;
    before_deduction?: Record<string, number>;
    template_excluded_chars_a?: number;
    template_excluded_chars_b?: number;
    unique_events?: Record<string, number>;
  };
  gaps: GapItem[];
}

export interface AnchorItem {
  anchor_id: string;
  extraction_id?: string | null;
  side: "A" | "B" | "SINGLE";
  input_id: string;
  unit_index: number | null;
  char_start: number | null;
  char_end: number | null;
  utf16_start: number | null;
  utf16_end: number | null;
  granularity: string;
  polygon_json?: string | null;
  logical_path?: string | null;
}

export interface EvidenceItem {
  evidence_id: string;
  event_id: string;
  parent_evidence_id: string | null;
  channel: string;
  type: string;
  field: string | null;
  old: string | null;
  new: string | null;
  explanation: string;
  review_status: ReviewStatus;
  review_version: number;
  anchors: AnchorItem[];
}

export interface PairEvidenceResponse {
  job_id: string;
  result_id: string;
  result_version: number;
  pair_id: string;
  availability: string;
  coverage: string;
  outcome: string;
  selected_units: number;
  fully_checked_units: number;
  gaps: GapItem[];
  evidence: EvidenceItem[];
}

export interface DocumentUnitItem {
  unit_index: number;
  text: string;
  has_visual: boolean;
  display_width: number | null;
  display_height: number | null;
}

export interface PairDocumentSide {
  input_id: string;
  display_name: string;
  original_relpath: string;
  detected_format: string;
  units: DocumentUnitItem[];
}

export interface PairDocumentResponse {
  result_id: string;
  pair_id: string;
  side_a: PairDocumentSide;
  side_b: PairDocumentSide;
}

export interface InputThumbnailResponse {
  input_id: string;
  unit_index: number;
  detected_format: string;
  display_name: string;
  thumbnail_data_uri: string | null;
}

export interface PdfAnnotation {
  kind: "link" | "signature" | "form" | "stamp" | "annotation" | "unknown";
  bbox: [number, number, number, number] | null;
}

export interface UnitPreviewResponse {
  input_id: string;
  unit_index: number;
  detected_format: string;
  display_name: string;
  image_data_uri: string | null;
  text: string | null;
  display_width: number | null;
  display_height: number | null;
  pdf_annotations?: PdfAnnotation[];
  annotation_pixels_changed?: boolean | null;
  view?: "original" | "ocr" | "plain";
  ocr_hidden_seals?: number;
  seal_blocks?: { text: string; bbox: PdfAnnotation["bbox"] }[];
}

export interface VisualRegistrationInfo {
  reliable: boolean;
  method: "same_size_exact" | "affine_block_ncc" | "failed";
  reason?: string | null;
  affine_matrix?: number[][] | null;
  inliers: number;
  total_blocks: number;
  reprojection_error_px?: number | null;
  overlap_ratio: number;
  non_overlap_pixels: number;
  ncc_score: number;
}

export interface VisualOverlayResponse {
  pair_id: string;
  page_a: number;
  page_b: number;
  visual_config_digest: string;
  changed_pixels: number;
  total_pixels: number;
  changed_ratio: number;
  resized_to_align: boolean;
  registration?: VisualRegistrationInfo;
  aligned_b_data_uri?: string;
  cache_hit: boolean;
  overlay_data_uri: string;
}

export interface CorpusRecord {
  corpus_id: string;
  domain_id: string;
  name: string;
  description: string;
  retention_days: number;
  status: string;
  created_at: string;
}

export interface CorpusVersionRecord {
  corpus_version_id: string;
  corpus_id: string;
  version_number: number;
  status: "DRAFT" | "FROZEN" | "REVOKED";
  manifest_digest: string;
  published_at: string | null;
  created_at: string;
}

export interface ExportRedactionOptions {
  reveal_text: boolean;
  reveal_images: boolean;
  reveal_comments: boolean;
  reveal_metadata: boolean;
}

export interface ExportRecordItem {
  export_id: string;
  format: ExportFormat;
  status: string;
  review_cutoff_seq: number;
  redaction: Partial<ExportRedactionOptions>;
  template_version: string;
  byte_length: number;
  sha256: string;
  created_by: string;
  created_at: string;
  download_url: string;
}
