-- VeriDiff Authoritative Database Schema v1 (M0 Frozen Baseline)
-- Design Doc v1.7 §5.2 & §5.4
-- Engine: SQLite 3 (WAL mode, foreign_keys=ON, sqlite_version >= 3.51.3 or patched WAL-reset fix)

PRAGMA foreign_keys = ON;

CREATE TABLE IF NOT EXISTS schema_migrations (
    version TEXT PRIMARY KEY,
    checksum TEXT NOT NULL,
    applied_at TEXT NOT NULL
);

-- ============================================================================
-- 1. Authorization Domains, Projects, Profiles, and Members
-- ============================================================================

CREATE TABLE IF NOT EXISTS domains (
    domain_id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    policy_version INTEGER NOT NULL DEFAULT 1,
    retention_days INTEGER NOT NULL DEFAULT 90 CHECK (retention_days >= 0),
    status TEXT NOT NULL DEFAULT 'ACTIVE' CHECK (status IN ('ACTIVE', 'FROZEN', 'DELETED')),
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS projects (
    project_id TEXT PRIMARY KEY,
    domain_id TEXT NOT NULL REFERENCES domains(domain_id),
    name TEXT NOT NULL,
    description TEXT NOT NULL DEFAULT '',
    retention_days INTEGER NOT NULL DEFAULT 90 CHECK (retention_days >= 0),
    active_profile_id TEXT,
    active_profile_version INTEGER,
    status TEXT NOT NULL DEFAULT 'ACTIVE' CHECK (status IN ('ACTIVE', 'CLEANUP_PENDING', 'DELETED')),
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_projects_domain ON projects(domain_id);

CREATE TABLE IF NOT EXISTS project_profiles (
    project_id TEXT NOT NULL REFERENCES projects(project_id),
    profile_id TEXT NOT NULL,
    profile_version INTEGER NOT NULL CHECK (profile_version >= 1),
    yaml_text TEXT NOT NULL,
    canonical_json TEXT NOT NULL,
    config_digest TEXT NOT NULL,
    created_by TEXT NOT NULL,
    created_at TEXT NOT NULL,
    PRIMARY KEY (project_id, profile_id, profile_version)
);

CREATE TABLE IF NOT EXISTS members (
    member_id TEXT PRIMARY KEY,
    project_id TEXT NOT NULL REFERENCES projects(project_id),
    user_id TEXT NOT NULL,
    capabilities_json TEXT NOT NULL,
    expires_at TEXT,
    revoked_at TEXT,
    policy_version INTEGER NOT NULL DEFAULT 1,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    UNIQUE (project_id, user_id)
);
CREATE INDEX IF NOT EXISTS idx_members_user ON members(user_id);

-- ============================================================================
-- 2. Immutable Blobs, Project File Instances, Uploads, and Folder Pairings
-- ============================================================================

CREATE TABLE IF NOT EXISTS blobs (
    blob_id TEXT PRIMARY KEY,
    domain_id TEXT NOT NULL REFERENCES domains(domain_id),
    sha256 TEXT NOT NULL,
    byte_length INTEGER NOT NULL CHECK (byte_length >= 0),
    detected_format TEXT NOT NULL,
    mime_type TEXT NOT NULL DEFAULT 'application/octet-stream',
    storage_relpath TEXT NOT NULL,
    created_at TEXT NOT NULL,
    UNIQUE (domain_id, sha256, byte_length)
);
CREATE INDEX IF NOT EXISTS idx_blobs_domain_sha ON blobs(domain_id, sha256);

CREATE TABLE IF NOT EXISTS project_files (
    project_file_id TEXT PRIMARY KEY,
    project_id TEXT NOT NULL REFERENCES projects(project_id),
    blob_id TEXT NOT NULL REFERENCES blobs(blob_id),
    original_relpath TEXT NOT NULL,
    normalized_relpath TEXT NOT NULL,
    display_name TEXT NOT NULL,
    role TEXT NOT NULL DEFAULT 'target' CHECK (role IN ('target', 'reference', 'exclude')),
    folder_group TEXT CHECK (folder_group IS NULL OR folder_group IN ('old', 'new')),
    default_scope_json TEXT NOT NULL DEFAULT '{}',
    status TEXT NOT NULL DEFAULT 'ACTIVE' CHECK (status IN ('ACTIVE', 'DELETED')),
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_project_files_project ON project_files(project_id);
CREATE INDEX IF NOT EXISTS idx_project_files_blob ON project_files(blob_id);

CREATE TABLE IF NOT EXISTS upload_sessions (
    upload_id TEXT PRIMARY KEY,
    project_id TEXT NOT NULL REFERENCES projects(project_id),
    operator_id TEXT NOT NULL,
    filename TEXT NOT NULL,
    original_relpath TEXT NOT NULL,
    role TEXT NOT NULL DEFAULT 'target' CHECK (role IN ('target', 'reference', 'exclude')),
    folder_group TEXT CHECK (folder_group IS NULL OR folder_group IN ('old', 'new')),
    total_bytes INTEGER NOT NULL CHECK (total_bytes >= 0),
    chunk_size INTEGER NOT NULL CHECK (chunk_size > 0),
    expected_sha256 TEXT,
    status TEXT NOT NULL DEFAULT 'OPEN' CHECK (status IN ('OPEN', 'COMPLETED', 'EXPIRED', 'ABORTED')),
    project_file_id TEXT REFERENCES project_files(project_file_id),
    expires_at TEXT NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS upload_chunks (
    upload_id TEXT NOT NULL REFERENCES upload_sessions(upload_id),
    chunk_no INTEGER NOT NULL CHECK (chunk_no >= 0),
    byte_offset INTEGER NOT NULL CHECK (byte_offset >= 0),
    byte_length INTEGER NOT NULL CHECK (byte_length >= 0),
    sha256 TEXT NOT NULL,
    staging_relpath TEXT NOT NULL,
    created_at TEXT NOT NULL,
    PRIMARY KEY (upload_id, chunk_no)
);

CREATE TABLE IF NOT EXISTS file_pairings (
    pairing_id TEXT PRIMARY KEY,
    project_id TEXT NOT NULL REFERENCES projects(project_id),
    pairing_version INTEGER NOT NULL CHECK (pairing_version >= 1),
    old_file_id TEXT REFERENCES project_files(project_file_id),
    new_file_id TEXT REFERENCES project_files(project_file_id),
    match_kind TEXT NOT NULL CHECK (match_kind IN ('EXACT_PATH', 'PROPOSED_NAME', 'PROPOSED_CONTENT', 'MANUAL', 'UNPAIRED_OLD', 'UNPAIRED_NEW')),
    status TEXT NOT NULL CHECK (status IN ('CONFIRMED', 'PENDING_CONFIRMATION', 'REJECTED', 'UNPAIRED')),
    confirmed_by TEXT,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_file_pairings_proj_ver ON file_pairings(project_id, pairing_version);

-- ============================================================================
-- 3. Document Units, Extractions, Exact OCR Cache, Features, and Index Generations
-- ============================================================================

CREATE TABLE IF NOT EXISTS units (
    unit_id TEXT PRIMARY KEY,
    blob_id TEXT NOT NULL REFERENCES blobs(blob_id),
    enumerator_version TEXT NOT NULL,
    unit_kind TEXT NOT NULL CHECK (unit_kind IN ('physical_page', 'image_frame', 'logical_section', 'sheet', 'slide', 'text_file')),
    unit_index INTEGER NOT NULL CHECK (unit_index >= 1),
    unit_locator TEXT NOT NULL,
    metadata_json TEXT NOT NULL DEFAULT '{}',
    created_at TEXT NOT NULL,
    UNIQUE (blob_id, enumerator_version, unit_locator)
);
CREATE INDEX IF NOT EXISTS idx_units_blob ON units(blob_id, unit_index);

CREATE TABLE IF NOT EXISTS extractions (
    extraction_id TEXT PRIMARY KEY,
    domain_id TEXT NOT NULL REFERENCES domains(domain_id),
    unit_id TEXT NOT NULL REFERENCES units(unit_id),
    native_key TEXT NOT NULL,
    adapter_digest TEXT NOT NULL,
    view TEXT NOT NULL DEFAULT 'default' CHECK (view IN ('default', 'original', 'accepted')),
    render_policy_digest TEXT NOT NULL,
    source_kind TEXT NOT NULL CHECK (source_kind IN ('native_fast_path', 'native_verified', 'hybrid_ocr', 'ocr_only', 'failed')),
    inline_text TEXT,
    text_artifact_relpath TEXT,
    char_count INTEGER NOT NULL DEFAULT 0 CHECK (char_count >= 0),
    geometry_json TEXT NOT NULL DEFAULT '{}',
    transforms_json TEXT NOT NULL DEFAULT '{}',
    region_inventory_json TEXT NOT NULL DEFAULT '[]',
    status TEXT NOT NULL CHECK (status IN ('PENDING', 'CHECKED', 'NEEDS_REVIEW', 'FAILED')),
    gap_reason TEXT,
    created_at TEXT NOT NULL,
    UNIQUE (domain_id, native_key)
);
CREATE INDEX IF NOT EXISTS idx_extractions_unit ON extractions(unit_id);

CREATE TABLE IF NOT EXISTS ocr_results (
    ocr_result_id TEXT PRIMARY KEY,
    domain_id TEXT NOT NULL REFERENCES domains(domain_id),
    ocr_key TEXT NOT NULL,
    input_digest TEXT NOT NULL,
    pipeline_digest TEXT NOT NULL,
    input_width INTEGER NOT NULL CHECK (input_width > 0),
    input_height INTEGER NOT NULL CHECK (input_height > 0),
    det_tensor_height INTEGER CHECK (det_tensor_height IS NULL OR det_tensor_height > 0),
    det_tensor_width INTEGER CHECK (det_tensor_width IS NULL OR det_tensor_width > 0),
    lines_json TEXT NOT NULL,
    artifact_relpath TEXT,
    backend_info_json TEXT NOT NULL DEFAULT '{}',
    created_at TEXT NOT NULL,
    UNIQUE (domain_id, ocr_key)
);
CREATE INDEX IF NOT EXISTS idx_ocr_results_input_pipe ON ocr_results(domain_id, input_digest, pipeline_digest);

CREATE TABLE IF NOT EXISTS ocr_links (
    ocr_link_id TEXT PRIMARY KEY,
    extraction_id TEXT NOT NULL REFERENCES extractions(extraction_id),
    region_id TEXT NOT NULL,
    ocr_result_id TEXT NOT NULL REFERENCES ocr_results(ocr_result_id),
    transform_to_display_json TEXT NOT NULL,
    retry_seq INTEGER NOT NULL DEFAULT 0 CHECK (retry_seq >= 0),
    purpose TEXT NOT NULL DEFAULT 'primary' CHECK (purpose IN ('primary', 'supplement', 'reread', 'conflict_check')),
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_ocr_links_extraction ON ocr_links(extraction_id);
CREATE INDEX IF NOT EXISTS idx_ocr_links_result ON ocr_links(ocr_result_id);

CREATE TABLE IF NOT EXISTS features (
    feature_id TEXT PRIMARY KEY,
    domain_id TEXT NOT NULL REFERENCES domains(domain_id),
    extraction_id TEXT NOT NULL REFERENCES extractions(extraction_id),
    feature_key TEXT NOT NULL,
    feature_kind TEXT NOT NULL,
    feature_config_digest TEXT NOT NULL,
    algorithm TEXT NOT NULL,
    model_id TEXT,
    dimensions INTEGER CHECK (dimensions IS NULL OR dimensions > 0),
    distance_metric TEXT,
    index_internal_key INTEGER,
    artifact_relpath TEXT,
    artifact_digest TEXT NOT NULL,
    payload_blob BLOB,
    created_at TEXT NOT NULL,
    UNIQUE (domain_id, feature_key)
);
CREATE INDEX IF NOT EXISTS idx_features_extraction ON features(extraction_id, feature_kind);

CREATE TABLE IF NOT EXISTS index_generations (
    index_gen_id TEXT PRIMARY KEY,
    domain_id TEXT NOT NULL REFERENCES domains(domain_id),
    feature_kind TEXT NOT NULL,
    feature_config_digest TEXT NOT NULL,
    scope_version TEXT NOT NULL,
    generation INTEGER NOT NULL CHECK (generation >= 1),
    status TEXT NOT NULL CHECK (status IN ('BUILDING', 'ACTIVE', 'RETIRED', 'FAILED')),
    member_count INTEGER NOT NULL DEFAULT 0 CHECK (member_count >= 0),
    manifest_relpath TEXT NOT NULL,
    manifest_digest TEXT NOT NULL,
    created_at TEXT NOT NULL,
    activated_at TEXT,
    UNIQUE (domain_id, feature_kind, feature_config_digest, scope_version, generation)
);

-- ============================================================================
-- 4. Corpora (Isolated Historical Libraries with Frozen Versions)
-- ============================================================================

CREATE TABLE IF NOT EXISTS corpora (
    corpus_id TEXT PRIMARY KEY,
    domain_id TEXT NOT NULL REFERENCES domains(domain_id),
    name TEXT NOT NULL,
    description TEXT NOT NULL DEFAULT '',
    retention_days INTEGER NOT NULL DEFAULT 365 CHECK (retention_days >= 0),
    status TEXT NOT NULL DEFAULT 'ACTIVE' CHECK (status IN ('ACTIVE', 'FROZEN', 'DELETED')),
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS corpus_members (
    corpus_member_id TEXT PRIMARY KEY,
    corpus_id TEXT NOT NULL REFERENCES corpora(corpus_id),
    user_id TEXT NOT NULL,
    capabilities_json TEXT NOT NULL,
    expires_at TEXT,
    revoked_at TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    UNIQUE (corpus_id, user_id)
);

CREATE TABLE IF NOT EXISTS corpus_versions (
    corpus_version_id TEXT PRIMARY KEY,
    corpus_id TEXT NOT NULL REFERENCES corpora(corpus_id),
    version_number INTEGER NOT NULL CHECK (version_number >= 1),
    status TEXT NOT NULL CHECK (status IN ('DRAFT', 'FROZEN', 'REVOKED')),
    manifest_digest TEXT NOT NULL,
    created_by TEXT NOT NULL,
    published_at TEXT,
    created_at TEXT NOT NULL,
    UNIQUE (corpus_id, version_number)
);

CREATE TABLE IF NOT EXISTS corpus_entries (
    corpus_entry_id TEXT PRIMARY KEY,
    corpus_version_id TEXT NOT NULL REFERENCES corpus_versions(corpus_version_id),
    blob_id TEXT NOT NULL REFERENCES blobs(blob_id),
    source_project_id TEXT,
    source_file_id TEXT,
    source_license_ref TEXT NOT NULL,
    display_name TEXT NOT NULL,
    original_relpath TEXT NOT NULL,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_corpus_entries_version ON corpus_entries(corpus_version_id);

-- ============================================================================
-- 5. Jobs, Frozen Input Snapshots, Work Items, and Monotonic Job Events
-- ============================================================================

CREATE TABLE IF NOT EXISTS jobs (
    job_id TEXT PRIMARY KEY,
    project_id TEXT NOT NULL REFERENCES projects(project_id),
    parent_result_id TEXT,
    compare_mode TEXT NOT NULL CHECK (compare_mode IN ('all_to_all', 'one_to_many', 'pair_diff', 'folder_pair_diff', 'corpus_search')),
    profile_id TEXT NOT NULL,
    profile_version INTEGER NOT NULL CHECK (profile_version >= 1),
    quality_tier TEXT NOT NULL CHECK (quality_tier IN ('fast_similarity', 'strict_audit')),
    frozen_config_json TEXT NOT NULL,
    config_digest TEXT NOT NULL,
    required_channels_json TEXT NOT NULL,
    pairing_version INTEGER,
    corpus_version_id TEXT REFERENCES corpus_versions(corpus_version_id),
    execution_policy_json TEXT NOT NULL DEFAULT '{}',
    run_epoch INTEGER NOT NULL DEFAULT 1 CHECK (run_epoch >= 1),
    status TEXT NOT NULL CHECK (status IN ('QUEUED', 'RUNNING', 'PAUSED', 'CANCELING', 'CANCELED', 'SUCCEEDED', 'FAILED')),
    stage TEXT NOT NULL DEFAULT 'INVENTORY' CHECK (stage IN ('INVENTORY', 'EXTRACT', 'MATCH', 'ENRICH', 'FINALIZE')),
    queue_position INTEGER,
    error_code TEXT,
    error_message TEXT,
    created_by TEXT NOT NULL,
    created_at TEXT NOT NULL,
    started_at TEXT,
    finished_at TEXT,
    updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_jobs_project_status ON jobs(project_id, status);

CREATE TABLE IF NOT EXISTS job_inputs (
    input_id TEXT PRIMARY KEY,
    job_id TEXT NOT NULL REFERENCES jobs(job_id),
    source_kind TEXT NOT NULL CHECK (source_kind IN ('project_file', 'corpus_entry')),
    project_file_id TEXT REFERENCES project_files(project_file_id),
    corpus_entry_id TEXT REFERENCES corpus_entries(corpus_entry_id),
    blob_id TEXT NOT NULL REFERENCES blobs(blob_id),
    role TEXT NOT NULL CHECK (role IN ('target', 'reference', 'exclude')),
    folder_group TEXT CHECK (folder_group IS NULL OR folder_group IN ('old', 'new')),
    scope_json TEXT NOT NULL DEFAULT '{}',
    selected_view TEXT NOT NULL DEFAULT 'default' CHECK (selected_view IN ('default', 'original', 'accepted')),
    display_name TEXT NOT NULL,
    original_relpath TEXT NOT NULL,
    created_at TEXT NOT NULL,
    CHECK (
        (source_kind = 'project_file' AND project_file_id IS NOT NULL AND corpus_entry_id IS NULL) OR
        (source_kind = 'corpus_entry' AND corpus_entry_id IS NOT NULL AND project_file_id IS NULL)
    )
);
CREATE INDEX IF NOT EXISTS idx_job_inputs_job ON job_inputs(job_id);

CREATE TABLE IF NOT EXISTS work_items (
    work_item_id TEXT PRIMARY KEY,
    job_id TEXT NOT NULL REFERENCES jobs(job_id),
    stage TEXT NOT NULL CHECK (stage IN ('INVENTORY', 'EXTRACT', 'MATCH', 'ENRICH', 'FINALIZE')),
    scope_key TEXT NOT NULL,
    config_digest TEXT NOT NULL,
    attempt_no INTEGER NOT NULL DEFAULT 1 CHECK (attempt_no >= 1),
    run_epoch INTEGER NOT NULL CHECK (run_epoch >= 1),
    lease_owner TEXT,
    lease_expires_at TEXT,
    upstream_version TEXT,
    pipeline_digest TEXT,
    artifact_relpath TEXT,
    artifact_digest TEXT,
    status TEXT NOT NULL CHECK (status IN ('PENDING', 'CLAIMED', 'COMMITTED', 'NEEDS_REVIEW', 'FAILED', 'SUPERSEDED')),
    error_code TEXT,
    error_message TEXT,
    elapsed_ms REAL,
    updated_at TEXT NOT NULL,
    UNIQUE (job_id, stage, scope_key, config_digest)
);
CREATE INDEX IF NOT EXISTS idx_work_items_job_status ON work_items(job_id, status);

CREATE TABLE IF NOT EXISTS job_events (
    job_id TEXT NOT NULL REFERENCES jobs(job_id),
    event_seq INTEGER NOT NULL CHECK (event_seq >= 1),
    run_epoch INTEGER NOT NULL CHECK (run_epoch >= 1),
    stage TEXT NOT NULL,
    event_type TEXT NOT NULL,
    payload_json TEXT NOT NULL,
    created_at TEXT NOT NULL,
    PRIMARY KEY (job_id, event_seq)
);

-- ============================================================================
-- 6. Frozen Results, Pairs, Evidence, Anchors, Reviews, and Exports
-- ============================================================================

CREATE TABLE IF NOT EXISTS results (
    result_id TEXT PRIMARY KEY,
    job_id TEXT NOT NULL UNIQUE REFERENCES jobs(job_id),
    project_id TEXT NOT NULL REFERENCES projects(project_id),
    result_version INTEGER NOT NULL DEFAULT 1 CHECK (result_version >= 1),
    parent_result_id TEXT REFERENCES results(result_id),
    availability TEXT NOT NULL CHECK (availability IN ('PRELIMINARY', 'FINAL')),
    coverage TEXT NOT NULL CHECK (coverage IN ('COMPLETE', 'PARTIAL', 'NONE')),
    outcome TEXT NOT NULL CHECK (outcome IN ('CHANGES_FOUND', 'NO_CHANGE_FOUND', 'MATCHES_FOUND', 'NO_MATCH_FOUND', 'INCONCLUSIVE')),
    selected_units INTEGER NOT NULL DEFAULT 0 CHECK (selected_units >= 0),
    fully_checked_units INTEGER NOT NULL DEFAULT 0 CHECK (fully_checked_units >= 0),
    gaps_json TEXT NOT NULL DEFAULT '[]',
    stats_rules_json TEXT NOT NULL DEFAULT '{}',
    summary_json TEXT NOT NULL DEFAULT '{}',
    actual_backend_json TEXT NOT NULL DEFAULT '{}',
    status TEXT NOT NULL DEFAULT 'ACTIVE' CHECK (status IN ('ACTIVE', 'UNAVAILABLE', 'DELETED')),
    frozen_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_results_project ON results(project_id);

CREATE TABLE IF NOT EXISTS pairs (
    pair_id TEXT PRIMARY KEY,
    result_id TEXT NOT NULL REFERENCES results(result_id),
    input_a_id TEXT NOT NULL REFERENCES job_inputs(input_id),
    input_b_id TEXT NOT NULL REFERENCES job_inputs(input_id),
    is_undirected INTEGER NOT NULL DEFAULT 0 CHECK (is_undirected IN (0, 1)),
    coverage TEXT NOT NULL CHECK (coverage IN ('COMPLETE', 'PARTIAL', 'NONE')),
    outcome TEXT NOT NULL CHECK (outcome IN ('CHANGES_FOUND', 'NO_CHANGE_FOUND', 'MATCHES_FOUND', 'NO_MATCH_FOUND', 'INCONCLUSIVE')),
    selected_units INTEGER NOT NULL DEFAULT 0 CHECK (selected_units >= 0),
    fully_checked_units INTEGER NOT NULL DEFAULT 0 CHECK (fully_checked_units >= 0),
    metrics_json TEXT NOT NULL DEFAULT '{}',
    gaps_json TEXT NOT NULL DEFAULT '[]',
    UNIQUE (result_id, input_a_id, input_b_id)
);
CREATE INDEX IF NOT EXISTS idx_pairs_result ON pairs(result_id);

CREATE TABLE IF NOT EXISTS evidence (
    evidence_id TEXT PRIMARY KEY,
    pair_id TEXT NOT NULL REFERENCES pairs(pair_id),
    event_id TEXT NOT NULL,
    parent_evidence_id TEXT REFERENCES evidence(evidence_id),
    channel TEXT NOT NULL CHECK (channel IN ('text', 'header_footer', 'critical_fields', 'visual', 'semantic', 'table', 'metadata')),
    evidence_type TEXT NOT NULL CHECK (evidence_type IN (
        'MATCH_EXACT', 'MATCH_FUZZY', 'DIFF_ADD', 'DIFF_DEL', 'DIFF_MOD', 'DIFF_MOVE',
        'FIELD_DIFF', 'VISUAL_DIFF', 'CONFLICT', 'NEEDS_REVIEW'
    )),
    field_name TEXT,
    old_text TEXT,
    new_text TEXT,
    source_info_json TEXT NOT NULL DEFAULT '{}',
    confidence REAL CHECK (confidence IS NULL OR (confidence >= 0.0 AND confidence <= 1.0)),
    explanation TEXT NOT NULL DEFAULT '',
    review_status TEXT NOT NULL DEFAULT 'PENDING' CHECK (review_status IN ('PENDING', 'CONFIRMED', 'IGNORED')),
    review_version INTEGER NOT NULL DEFAULT 1 CHECK (review_version >= 1),
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_evidence_pair ON evidence(pair_id, channel);
CREATE INDEX IF NOT EXISTS idx_evidence_event ON evidence(event_id);

CREATE TABLE IF NOT EXISTS anchors (
    anchor_id TEXT PRIMARY KEY,
    evidence_id TEXT NOT NULL REFERENCES evidence(evidence_id),
    side TEXT NOT NULL CHECK (side IN ('A', 'B', 'SINGLE')),
    input_id TEXT NOT NULL REFERENCES job_inputs(input_id),
    extraction_id TEXT REFERENCES extractions(extraction_id),
    unit_index INTEGER CHECK (unit_index IS NULL OR unit_index >= 1),
    char_start INTEGER CHECK (char_start IS NULL OR char_start >= 0),
    char_end INTEGER CHECK (char_end IS NULL OR char_end >= 0),
    utf16_start INTEGER CHECK (utf16_start IS NULL OR utf16_start >= 0),
    utf16_end INTEGER CHECK (utf16_end IS NULL OR utf16_end >= 0),
    granularity TEXT NOT NULL CHECK (granularity IN ('char', 'line', 'region', 'paragraph', 'cell', 'file')),
    polygon_json TEXT,
    logical_path TEXT,
    seq_order INTEGER NOT NULL DEFAULT 0 CHECK (seq_order >= 0),
    CHECK (char_start IS NULL OR char_end IS NULL OR char_end >= char_start),
    CHECK (utf16_start IS NULL OR utf16_end IS NULL OR utf16_end >= utf16_start)
);
CREATE INDEX IF NOT EXISTS idx_anchors_evidence ON anchors(evidence_id, side, seq_order);

CREATE TABLE IF NOT EXISTS reviews (
    review_id TEXT PRIMARY KEY,
    evidence_id TEXT NOT NULL REFERENCES evidence(evidence_id),
    review_version INTEGER NOT NULL CHECK (review_version >= 1),
    operator_id TEXT NOT NULL,
    review_status TEXT NOT NULL CHECK (review_status IN ('PENDING', 'CONFIRMED', 'IGNORED')),
    comment TEXT NOT NULL DEFAULT '',
    inherited_from_review_id TEXT REFERENCES reviews(review_id),
    created_at TEXT NOT NULL,
    UNIQUE (evidence_id, review_version)
);
CREATE INDEX IF NOT EXISTS idx_reviews_evidence ON reviews(evidence_id, review_version);

CREATE TABLE IF NOT EXISTS exports (
    export_id TEXT PRIMARY KEY,
    project_id TEXT NOT NULL REFERENCES projects(project_id),
    result_id TEXT NOT NULL REFERENCES results(result_id),
    format TEXT NOT NULL CHECK (format IN ('html', 'docx', 'redline_docx', 'json', 'csv')),
    review_cutoff_seq INTEGER NOT NULL DEFAULT 0 CHECK (review_cutoff_seq >= 0),
    filter_json TEXT NOT NULL DEFAULT '{}',
    redaction_json TEXT NOT NULL DEFAULT '{}',
    template_version TEXT NOT NULL,
    status TEXT NOT NULL CHECK (status IN ('QUEUED', 'RUNNING', 'READY', 'FAILED', 'DISABLED', 'EXPIRED')),
    file_relpath TEXT,
    sha256 TEXT,
    byte_length INTEGER CHECK (byte_length IS NULL OR byte_length >= 0),
    manifest_json TEXT NOT NULL DEFAULT '{}',
    created_by TEXT NOT NULL,
    created_at TEXT NOT NULL,
    expires_at TEXT
);
CREATE INDEX IF NOT EXISTS idx_exports_project_result ON exports(project_id, result_id);

-- ============================================================================
-- 7. Idempotency, Cleanup Plans/Receipts, and Minimal Audit Logs
-- ============================================================================

CREATE TABLE IF NOT EXISTS idempotency_keys (
    scope_key TEXT NOT NULL,
    idempotency_key TEXT NOT NULL,
    request_digest TEXT NOT NULL,
    response_status INTEGER NOT NULL,
    resource_id TEXT,
    response_json TEXT NOT NULL,
    created_at TEXT NOT NULL,
    expires_at TEXT,
    PRIMARY KEY (scope_key, idempotency_key)
);

CREATE TABLE IF NOT EXISTS cleanups (
    cleanup_id TEXT PRIMARY KEY,
    project_id TEXT NOT NULL REFERENCES projects(project_id),
    plan_version INTEGER NOT NULL CHECK (plan_version >= 1),
    status TEXT NOT NULL CHECK (status IN ('PLANNED', 'RUNNING', 'COMPLETED', 'PARTIAL_FAILED')),
    plan_json TEXT NOT NULL,
    receipt_json TEXT NOT NULL DEFAULT '{}',
    operator_id TEXT NOT NULL,
    created_at TEXT NOT NULL,
    completed_at TEXT
);
CREATE INDEX IF NOT EXISTS idx_cleanups_project ON cleanups(project_id);

CREATE TABLE IF NOT EXISTS audit_logs (
    audit_id TEXT PRIMARY KEY,
    domain_id TEXT,
    project_id TEXT,
    job_id TEXT,
    event_type TEXT NOT NULL,
    operator_id TEXT NOT NULL,
    error_code TEXT,
    outcome TEXT NOT NULL,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_audit_logs_created ON audit_logs(created_at);
