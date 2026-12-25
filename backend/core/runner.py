"""End-to-end M1 job orchestration runner: extraction, caching, similarity/diff, and crash recovery (§2 & §5.4)."""

from __future__ import annotations

import json
import time
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext
from dataclasses import asdict, dataclass, field, replace
from functools import cached_property
from pathlib import Path
from threading import Lock
from typing import Any

import numpy as np

from backend.adapters import mineru_adapter as mineru
from backend.adapters.docx_adapter import DOCX_ADAPTER_VERSION, extract_docx_dual_views
from backend.adapters.image_adapter import IMAGE_ADAPTER_VERSION, load_image_frames
from backend.adapters.ofd_adapter import OFD_ADAPTER_VERSION, OfdAuditResult, inspect_ofd_audit
from backend.adapters.pdf_adapter import PDF_ADAPTER_VERSION, PdfAdapter
from backend.adapters.pptx_adapter import PPTX_ADAPTER_VERSION, extract_pptx_presentation
from backend.adapters.text_adapter import TEXT_ADAPTER_VERSION, load_text_document
from backend.adapters.xlsx_adapter import XLSX_ADAPTER_VERSION, extract_xlsx_workbook
from backend.core.pairings import load_pairing_snapshot
from backend.core.runtime_settings import RuntimeSettingsStore
from backend.core.visual_checks import VisualPage, compare_pages_detailed, store_page
from backend.pipeline.diff import (
    HeaderFooterItem,
    PageTextUnit,
    StitchedDocument,
    build_plain_stitched_document,
    diff_stitched_documents,
)
from backend.pipeline.fields import CriticalField, extract_critical_fields
from backend.pipeline.metrics import determine_outcome_and_coverage, subtract_intervals
from backend.pipeline.similarity import SimilarityDocInput, run_similarity_analysis
from backend.pipeline.table_compare import (
    TableSheetGrid,
    build_grid_from_csv,
    build_grid_from_xlsx_sheet,
    compare_table_sheets,
)
from backend.pipeline.table_fields import fields_in_block
from backend.pipeline.visual_index import (
    IndexedVisualEntry,
    VisualHashIndex,
    build_visual_clusters,
)
from backend.storage.artifacts import ArtifactStore
from backend.storage.db import DatabaseManager
from backend.storage.writer import (
    EpochMismatchError,
    SingleWriter,
    build_native_key,
    sha256_canonical,
)


@dataclass
class ExtractedInputDoc:
    input_id: str
    project_file_id: str | None
    role: str
    display_name: str
    detected_format: str
    selected_units: int
    fully_checked_units: int
    stitched: StitchedDocument
    visuals: dict[int, VisualPage] = field(default_factory=dict)
    extraction_ids: dict[int, str] = field(default_factory=dict)
    table_sheets: list[TableSheetGrid] = field(default_factory=list)
    gaps: list[dict[str, Any]] = field(default_factory=list)
    backend: dict[str, Any] = field(default_factory=dict)

    @cached_property
    def critical_fields(self) -> list[CriticalField]:
        text = self.stitched.body_text
        if self.stitched.tables:
            return [
                item
                for block, start, _, _ in self.stitched.paragraphs
                for item in fields_in_block(block, start, self.stitched.tables.get(start))
            ]
        if not self.stitched.barriers:
            return extract_critical_fields(text)
        return [
            replace(item, char_start=start + item.char_start, char_end=start + item.char_end)
            for start, end in subtract_intervals([(0, len(text))], self.stitched.barriers)
            for item in extract_critical_fields(text[start:end])
        ]


def _parse_page_scope(scope: dict[str, Any], total_units: int) -> list[int]:
    """Parse 1-based inclusive page/unit range string like '1-3,5' (§3.1)."""
    raw = scope.get("pages")
    if not raw:
        return list(range(1, total_units + 1))
    selected: set[int] = set()
    for part in str(raw).split(","):
        part = part.strip()
        if not part:
            continue
        if "-" in part:
            s_str, e_str = part.split("-", 1)
            s_i, e_i = int(s_str), int(e_str)
            if s_i < 1 or e_i < s_i or e_i > total_units:
                raise ValueError(f"Page range {part!r} out of bounds 1..{total_units}")
            selected.update(range(s_i, e_i + 1))
        else:
            p_i = int(part)
            if p_i < 1 or p_i > total_units:
                raise ValueError(f"Page {p_i} out of bounds 1..{total_units}")
            selected.add(p_i)
    if not selected:
        raise ValueError("未选择有效页面")
    return sorted(selected)


def _match_anchors(doc: ExtractedInputDoc, side: str, start: int, end: int) -> list[dict[str, Any]]:
    return doc.stitched.anchors(side, doc.input_id, start, end)


_SIMILARITY_CRITICAL_FIELD_TYPES = frozenset({"amount", "date", "percentage", "score"})


def _exact_items(
    doc: ExtractedInputDoc, side: str, channels: list[str], excluded: list[tuple[int, int]],
) -> dict[tuple[str, str, str], list[dict[str, Any]]]:
    items: dict[tuple[str, str, str], list[dict[str, Any]]] = {}
    if "critical_fields" in channels:
        cursor = 0
        for field_item in doc.critical_fields:
            if field_item.field_type not in _SIMILARITY_CRITICAL_FIELD_TYPES:
                continue
            if field_item.field_type == "date" and (field_item.canonical_value or "").startswith("DAY-"):
                continue
            start, end = field_item.char_start, field_item.char_end
            while cursor < len(excluded) and excluded[cursor][1] <= start:
                cursor += 1
            if cursor < len(excluded) and excluded[cursor][0] < end:
                continue
            key = ("critical_fields", field_item.field_type, field_item.raw_text)
            items.setdefault(key, []).extend(_match_anchors(doc, side, start, end))
    if "header_footer" in channels:
        for item in doc.stitched.header_footer_items:
            if item.position == "page_number":
                continue
            key = ("header_footer", item.position, item.text)
            items.setdefault(key, []).append(item.anchor(side, doc.input_id))
    return items


def _checked_units(docs: list[ExtractedInputDoc], gaps: list[dict[str, Any]]) -> int:
    missing: dict[str, set[int | None]] = {}
    for gap in gaps:
        missing.setdefault(gap["input_id"], set()).add(gap["page"])
    checked = 0
    for doc in docs:
        pages = missing.get(doc.input_id, set())
        if doc.role != "exclude" and None not in pages:
            checked += min(doc.fully_checked_units, max(0, doc.selected_units - len(pages)))
    return checked


class JobRunner:
    """Executes queued/resumed VeriDiff jobs with versioned caching and epoch-fenced checkpoints."""

    def __init__(
        self,
        db: DatabaseManager,
        store: ArtifactStore,
        writer: SingleWriter,
        *,
        settings_store: RuntimeSettingsStore | None = None,
    ) -> None:
        self.settings_store = settings_store or RuntimeSettingsStore()
        self._pool: ThreadPoolExecutor | None = None
        self._execution_lock = Lock()
        self.db = db
        self.store = store
        self.writer = writer

    def _load_job_context(self, job_id: str) -> tuple[dict[str, Any], str, list[dict[str, Any]]]:
        with self.db.read_connection() as conn:
            job_row = conn.execute("SELECT * FROM jobs WHERE job_id = ?;", (job_id,)).fetchone()
            if job_row is None:
                raise KeyError(f"Job not found: {job_id}")
            proj_row = conn.execute(
                "SELECT domain_id FROM projects WHERE project_id = ?;",
                (job_row["project_id"],),
            ).fetchone()
            input_rows = conn.execute(
                """
                SELECT ji.*, b.storage_relpath, b.detected_format, b.sha256
                FROM job_inputs ji
                JOIN blobs b ON ji.blob_id = b.blob_id
                WHERE ji.job_id = ?
                ORDER BY ji.created_at, ji.input_id;
                """,
                (job_id,),
            ).fetchall()
        return dict(job_row), str(proj_row["domain_id"]), [dict(r) for r in input_rows]

    def _restore_mineru_units(
        self, doc: ExtractedInputDoc, domain_id: str, keys: dict[int, str],
    ) -> dict[int, dict]:
        units = {}
        for number, key in keys.items():
            hit = self.writer.lookup_extraction(domain_id=domain_id, native_key=key)
            if hit is None:
                continue
            geom = json.loads(hit["geometry_json"])
            if geom.pop("checksum", None) != sha256_canonical(geom) or geom["page"] != number:
                raise mineru.MineruParseError("MinerU 缓存完整性校验失败")
            if hit["inline_text"] != mineru.physical_text(geom):
                raise mineru.MineruParseError("MinerU 缓存原文校验失败")
            if "visual_page" in geom:
                visual = VisualPage(**geom["visual_page"])
                if not (self.store.data_root / visual.path).is_file():
                    continue
                doc.visuals[number] = visual
            units[number] = geom
            doc.extraction_ids[number] = hit["extraction_id"]
        return units

    def _prepare_mineru_page(
        self, doc: ExtractedInputDoc, geom: dict, *, pdf: PdfAdapter | None,
        ofd_audit: OfdAuditResult | None,
        pixels: np.ndarray | None, domain_id: str, blob_id: str,
        visual_required: bool, algorithm: str,
    ) -> tuple[str, list[dict]]:
        """用原页核对 SDK 输出，保留实际显示尺寸及复核依据。"""
        number = geom["page"]
        geom["backend"] = doc.backend
        report = None
        if pdf:
            report, pixels = pdf.inspect_for_mineru(number, visual_required=visual_required)
            width, height = report.display_width, report.display_height
            if report.annot_count:
                geom["pdf_annotations"] = [asdict(item) for item in report.annotations]
                geom["annotation_pixels_changed"] = report.annotation_pixels_changed
                if report.annotation_review_keys:
                    geom["annotation_review_keys"] = report.annotation_review_keys
        elif ofd_audit is not None:
            width, height = ofd_audit.page_sizes_pt.get(number, (595.0, 842.0))
        elif pixels is not None:
            height, width = pixels.shape[:2]
        else:
            raise mineru.MineruParseError("缺少原图像素")
        geom.update(display_width=width, display_height=height)
        if pixels is not None and (visual_required or not pdf):
            visual = store_page(self.store, domain_id, blob_id, number, pixels, algorithm)
            doc.visuals[number] = visual
            geom.update(visual_page=asdict(visual), preview_relpath=visual.path)
        reasons = mineru.coverage_gaps(geom["blocks"], pixels, report)
        if ofd_audit is not None:
            reasons.extend(g["reason"] for g in ofd_audit.page_gaps.get(number, ()))
        # 标识新结果的文字口径，历史预览仍保留当时参与比对的原文。
        geom["seals_separated"] = True
        geom["gap_reasons"] = reasons
        geom["gap_reason"] = reasons[0] if reasons else None
        if ofd_audit is not None or geom.get("native_fast_path"):
            source = "native_fast_path"
        else:
            source = "hybrid_ocr" if report and report.native_text.strip() else "ocr_only"
        return source, [r.to_dict() for r in report.regions] if report else []

    def _extract_mineru(
        self, *, job_id: str, run_epoch: int, domain_id: str, config: dict, config_digest: str,
        inp: dict, file_path: Path, scope: dict, committed_scopes: set[str],
        visual_required: bool, algorithm: str, separate_hf: bool,
        header_footer_required: bool = False,
        maybe_interrupt: Callable[[], None],
    ) -> ExtractedInputDoc:
        """按完整选页上下文解析，按物理单元发布、缓存和检查点恢复。"""
        input_id, blob_id = inp["input_id"], inp["blob_id"]
        fmt = inp["detected_format"].lower()
        is_pdf = fmt == "pdf"
        is_ofd = fmt == "ofd"
        is_paged = is_pdf or is_ofd
        label = "page" if is_paged else "frame"
        enumerator = (
            PDF_ADAPTER_VERSION if is_pdf else OFD_ADAPTER_VERSION if is_ofd else IMAGE_ADAPTER_VERSION
        )
        settings = self.settings_store.current()
        runtime = mineru.verify_runtime(settings)
        if config.get("mineru_runtime", runtime) != runtime:
            raise mineru.MineruUnavailableError("MinerU 运行环境与任务快照不符")
        tier = mineru.mineru_tier(config, fmt)
        mineru.require_tier_available(runtime, tier)
        eff_intra, eff_inter = settings.resolved_threads()
        backend = {
            "device": settings.device_mode,
            "small_backend": settings.small_backend,
            "intra_op_threads": eff_intra,
            "inter_op_threads": eff_inter,
            "ocr_engine": "mineru",
            "tier": tier,
            **runtime,
        }
        doc = ExtractedInputDoc(
            input_id, inp.get("project_file_id"), inp["role"], inp["display_name"],
            fmt, 0, 0, StitchedDocument("", [], [], []), backend=backend,
        )

        def check_active() -> None:
            with self.db.read_connection() as conn:
                active = conn.execute(
                    "SELECT 1 FROM jobs WHERE job_id=? AND run_epoch=? AND status='RUNNING'",
                    (job_id, run_epoch),
                ).fetchone()
            if not active:
                raise EpochMismatchError("解析任务已停止")

        ofd_audit = inspect_ofd_audit(file_path) if is_ofd else None
        if ofd_audit is not None:
            for g in ofd_audit.document_gaps:
                doc.gaps.append(
                    {"input_id": input_id, "page": g.get("page"), "channel": "text", "reason": g["reason"]}
                )
            if ofd_audit.page_count <= 0:
                doc.selected_units = 1
                return doc

        with PdfAdapter(file_path) if is_pdf else nullcontext() as pdf:
            frames = {}
            if pdf:
                selected = _parse_page_scope(scope, pdf.page_count)
                pages = selected
            elif ofd_audit is not None:
                selected = _parse_page_scope(scope, ofd_audit.page_count)
                pages = selected
            else:
                images = load_image_frames(file_path)
                selected = _parse_page_scope(scope, images.frame_count)
                for gap in images.gaps:
                    if gap["frame"] is None or gap["frame"] in selected:
                        doc.gaps.append({"input_id": input_id, "page": gap["frame"],
                                         "channel": "visual", "reason": gap["reason"]})
                frames = {f.frame_index: f.image_rgb for f in images.frames
                          if f.frame_index in selected and f.image_rgb is not None}
                pages = list(frames)
            doc.selected_units = max(len(selected), 1)
            use_native_fast_path = (
                is_pdf
                and not header_footer_required
                and config.get("quality_tier") == "fast_similarity"
                and (config.get("ocr") or {}).get("native_fast_path", "auto") == "auto"
            )
            policy = sha256_canonical({
                "scope": selected, "backend": backend, "enumerator": enumerator,
                "ocr_mode": "auto" if is_paged else "ocr", "separate_hf": separate_hf,
                "visual": visual_required, "algorithm": algorithm, "dpi": 150, "visual_version": 4,
                "native_fast_path": use_native_fast_path,
            })
            keys = {
                number: build_native_key(
                    domain_id=domain_id, blob_id=blob_id, unit_locator=f"{label}:{number}",
                    adapter_digest=mineru.MINERU_ADAPTER_VERSION, view="default",
                    render_policy_digest=policy,
                ) for number in pages
            }
            units = self._restore_mineru_units(doc, domain_id, keys)

            started = time.perf_counter()
            parsed: dict[int, dict[str, Any]] = {}
            fast_pages_count = 0
            mineru_pages: list[int] = []
            if len(units) != len(pages):
                if use_native_fast_path and pdf is not None:
                    need_mineru = False
                    non_fast_pages: list[int] = []
                    for pno in pages:
                        if pno in units:
                            if not units[pno].get("native_fast_path"):
                                non_fast_pages.append(pno)
                            continue
                        fast_geom = pdf.extract_native_fast_path_page(pno)
                        if fast_geom is not None:
                            parsed[pno] = fast_geom
                            fast_pages_count += 1
                        else:
                            non_fast_pages.append(pno)
                            need_mineru = True
                    mineru_pages = non_fast_pages if need_mineru else []
                else:
                    mineru_pages = list(pages)

            if mineru_pages:
                result = mineru.parse_document(
                    pdf=file_path if is_paged else None,
                    frames=frames,
                    pages=mineru_pages,
                    tier=backend["tier"],
                    directory=self.store.job_temp_dir(job_id, run_epoch),
                    check_active=check_active,
                    source_format="pdf" if is_pdf else "ofd" if is_ofd else "image",
                    settings=settings,
                )
                if result.runtime:
                    doc.backend.update(
                        {
                            k: v
                            for k, v in result.runtime.items()
                            if k
                            in {
                                "device",
                                "small_backend",
                                "provider",
                                "adapter",
                                "adapter_kind",
                                "reason",
                                "intra_op_threads",
                                "inter_op_threads",
                            }
                        }
                    )
                for p in result.pages:
                    parsed[p["page"]] = p
            if is_pdf:
                cached_fast = sum(1 for g in units.values() if g.get("native_fast_path"))
                doc.backend["native_fast_path_pages"] = fast_pages_count + cached_fast
                doc.backend["mineru_pages"] = len(pages) - doc.backend["native_fast_path_pages"]

            for number in pages:
                check_active()
                scope_key = f"{input_id}:{label}:{number}"
                cached = number in units
                if not cached:
                    geom = parsed[number]
                    source, inventory = self._prepare_mineru_page(
                        doc, geom, pdf=pdf, ofd_audit=ofd_audit, pixels=frames.get(number),
                        domain_id=domain_id, blob_id=blob_id,
                        visual_required=visual_required, algorithm=algorithm,
                    )
                    reason = geom["gap_reason"]
                    unit_id = self.writer.upsert_unit(
                        blob_id=blob_id, enumerator_version=enumerator,
                        unit_kind="physical_page" if is_paged else "image_frame",
                        unit_index=number, unit_locator=f"{label}:{number}",
                    )
                    doc.extraction_ids[number] = self.writer.save_extraction(
                        domain_id=domain_id, unit_id=unit_id, native_key=keys[number],
                        adapter_digest=mineru.MINERU_ADAPTER_VERSION, view="default",
                        render_policy_digest=policy,
                        source_kind=source,
                        inline_text=mineru.physical_text(geom),
                        status="NEEDS_REVIEW" if reason else "CHECKED",
                        geometry={**geom, "checksum": sha256_canonical(geom)},
                        region_inventory=inventory,
                        gap_reason=reason,
                    )
                    units[number] = geom
                if scope_key not in committed_scopes:
                    self.writer.commit_work_item(
                        job_id=job_id, run_epoch=run_epoch, stage="EXTRACT", scope_key=scope_key,
                        config_digest=config_digest, pipeline_digest=policy,
                        elapsed_ms=(time.perf_counter() - started) * 1000,
                        event_payload={
                            "input_id": input_id,
                            label: number,
                            "cache_hit": cached,
                            "engine": "pdfium_native" if units[number].get("native_fast_path") else "mineru",
                            "tier": backend["tier"],
                        },
                    )
                    maybe_interrupt()
                started = time.perf_counter()

        doc.stitched, uncertain = mineru.build_document(
            [units[n] for n in pages], separate_hf=separate_hf, is_pdf=is_paged,
        )
        review_groups = mineru.annotation_review_groups(
            {
                n: units[n]["annotation_review_keys"]
                for n in pages
                if "annotation_review_keys" in units[n]
            }
        )
        has_doc_gap = bool(ofd_audit and ofd_audit.document_gaps)
        for number in pages:
            reasons = units[number]["gap_reasons"]
            if number in uncertain:
                doc.gaps.append({"input_id": input_id, "page": number, "channel": "text",
                                 "reason": "MINERU_CONTINUATION_REVIEW"})
            for reason in reasons:
                gap = {"input_id": input_id, "page": number, "channel": "text", "reason": reason}
                if reason in mineru.ANNOTATION_REVIEW_REASONS:
                    gap.update(review_groups.get(number, {}))
                doc.gaps.append(gap)
            if not reasons and number not in uncertain and not has_doc_gap:
                doc.fully_checked_units += 1
        return doc

    def _extract_input(
        self,
        *,
        job_id: str,
        run_epoch: int,
        domain_id: str,
        config: dict[str, Any],
        config_digest: str,
        required_channels: list[str],
        inp: dict[str, Any],
        committed_scopes: set[str],
        interrupt_counter: list[int] | None = None,
    ) -> ExtractedInputDoc:
        fmt = str(inp["detected_format"]).lower()
        is_image = fmt not in {"pdf", "ofd"} and fmt in mineru.SUPPORTED_FORMATS
        input_id = str(inp["input_id"])
        blob_id = str(inp["blob_id"])
        file_path = (self.store.data_root / str(inp["storage_relpath"])).resolve()
        scope = json.loads(inp["scope_json"] or "{}")
        selected_view = str(inp.get("selected_view") or "accepted")
        separate_hf = (config.get("matching") or {}).get("header_footer_channel", "separate") == "separate"
        visual_required = "visual" in required_channels
        needs_text = bool(mineru.TEXT_CHANNELS.intersection(required_channels))
        algorithm = config.get("visual", {}).get("candidate_algorithm", "pdq256")
        render_policy = {
            "dpi": 150, "visual_required": visual_required,
            "needs_text": needs_text, "algorithm": algorithm, "visual_version": 4,
        }
        render_policy_digest = sha256_canonical(render_policy)

        extra_hf: list[HeaderFooterItem] = []
        gaps: list[dict[str, Any]] = []
        visuals: dict[int, VisualPage] = {}
        extraction_ids: dict[int, str] = {}
        table_sheets: list[TableSheetGrid] = []
        selected_units = 0
        fully_checked_units = 0

        def _maybe_interrupt() -> None:
            if interrupt_counter is not None:
                interrupt_counter[0] -= 1
                if interrupt_counter[0] <= 0:
                    self.writer.pause_job(job_id, run_epoch=run_epoch, reason="SIMULATED_INTERRUPT_FOR_RECOVERY")
                    raise EpochMismatchError("任务已暂停")

        if fmt in mineru.SUPPORTED_FORMATS and needs_text:
            return self._extract_mineru(
                job_id=job_id, run_epoch=run_epoch, domain_id=domain_id, config=config,
                config_digest=config_digest, inp=inp, file_path=file_path, scope=scope,
                committed_scopes=committed_scopes, visual_required=visual_required,
                algorithm=algorithm, separate_hf=separate_hf,
                header_footer_required="header_footer" in required_channels,
                maybe_interrupt=_maybe_interrupt,
            )

        if fmt == "pdf":
            # 纯视觉模式：仅渲染页面并生成视觉特征，不启动 MinerU。
            with PdfAdapter(file_path) as adapter:
                target_pages = _parse_page_scope(scope, adapter.page_count)
                selected_units = len(target_pages)
                for pno in target_pages:
                    scope_key = f"{input_id}:page:{pno}"
                    native_key = build_native_key(
                        domain_id=domain_id,
                        blob_id=blob_id,
                        unit_locator=f"page:{pno}",
                        adapter_digest=PDF_ADAPTER_VERSION,
                        view="default",
                        render_policy_digest=render_policy_digest,
                    )
                    cached_ext = self.writer.lookup_extraction(domain_id=domain_id, native_key=native_key)
                    if cached_ext is not None:
                        prev = json.loads(cached_ext["geometry_json"] or "{}").get("preview_relpath")
                        if prev and not (self.store.data_root / prev).is_file():
                            cached_ext = None
                    if cached_ext is not None:
                        extraction_ids[pno] = str(cached_ext["extraction_id"])
                        geom = json.loads(cached_ext["geometry_json"] or "{}")
                        if "visual_page" in geom:
                            visuals[pno] = VisualPage(**geom["visual_page"])
                        fully_checked_units += 1
                        if scope_key not in committed_scopes:
                            self.writer.commit_work_item(
                                job_id=job_id,
                                run_epoch=run_epoch,
                                stage="EXTRACT",
                                scope_key=scope_key,
                                config_digest=config_digest,
                                pipeline_digest="extraction_cache_hit",
                                elapsed_ms=0.0,
                                event_payload={"input_id": input_id, "page": pno, "cache_hit": True},
                            )
                        continue

                    t0 = time.perf_counter()
                    unit_id = self.writer.upsert_unit(
                        blob_id=blob_id,
                        enumerator_version=PDF_ADAPTER_VERSION,
                        unit_kind="physical_page",
                        unit_index=pno,
                        unit_locator=f"page:{pno}",
                    )
                    rendered = adapter.render_page(pno, dpi=150.0)
                    page = store_page(self.store, domain_id, blob_id, pno, rendered.image_rgb, algorithm)
                    visuals[pno] = page
                    geom_meta = {
                        "display_width": rendered.transforms.display_width,
                        "display_height": rendered.transforms.display_height,
                        "visual_page": asdict(page),
                        "preview_relpath": page.path,
                    }
                    ext_id = self.writer.save_extraction(
                        domain_id=domain_id,
                        unit_id=unit_id,
                        native_key=native_key,
                        adapter_digest=PDF_ADAPTER_VERSION,
                        view="default",
                        render_policy_digest=render_policy_digest,
                        source_kind="native_verified",
                        inline_text="",
                        status="CHECKED",
                        geometry=geom_meta,
                    )
                    extraction_ids[pno] = ext_id
                    fully_checked_units += 1
                    self.writer.commit_work_item(
                        job_id=job_id,
                        run_epoch=run_epoch,
                        stage="EXTRACT",
                        scope_key=scope_key,
                        config_digest=config_digest,
                        pipeline_digest=PDF_ADAPTER_VERSION,
                        elapsed_ms=(time.perf_counter() - t0) * 1000.0,
                        event_payload={"input_id": input_id, "page": pno, "visual_only": True},
                    )
                    _maybe_interrupt()
            stitched = StitchedDocument("", [], [], [])

        elif fmt == "ofd":
            audit = inspect_ofd_audit(file_path)
            selected_units = max(audit.page_count, 1)
            gaps.append(
                {
                    "input_id": input_id,
                    "page": None,
                    "channel": "visual",
                    "reason": "OFD_VISUAL_RENDERING_UNAVAILABLE",
                }
            )
            stitched = StitchedDocument("", [], [], [])

        elif fmt == "docx":
            selected_units = 1
            scope_key = f"{input_id}:docx:{selected_view}"
            dual = extract_docx_dual_views(file_path)
            chosen_paras = (
                dual.original_paragraphs if selected_view == "original" else dual.accepted_paragraphs
            )
            body_text = "\n".join(p.text for p in chosen_paras)
            unit_id = self.writer.upsert_unit(
                blob_id=blob_id,
                enumerator_version=DOCX_ADAPTER_VERSION,
                unit_kind="logical_section",
                unit_index=1,
                unit_locator="body",
            )
            native_key = build_native_key(
                domain_id=domain_id,
                blob_id=blob_id,
                unit_locator="body",
                adapter_digest=DOCX_ADAPTER_VERSION,
                view=selected_view,
                render_policy_digest=render_policy_digest,
            )
            doc_status = "NEEDS_REVIEW" if dual.gaps else "CHECKED"
            ext_id = self.writer.save_extraction(
                domain_id=domain_id,
                unit_id=unit_id,
                native_key=native_key,
                adapter_digest=DOCX_ADAPTER_VERSION,
                view=selected_view,
                render_policy_digest=render_policy_digest,
                source_kind="native_fast_path",
                inline_text=body_text,
                status=doc_status,
                gap_reason=dual.gaps[0]["reason"] if dual.gaps else None,
            )
            extraction_ids[1] = ext_id
            for g in dual.gaps:
                gaps.append({"input_id": input_id, "page": None, "channel": "text", "reason": g["reason"]})
            if not dual.gaps:
                fully_checked_units = 1
            for h_vals in dual.headers.values():
                val = h_vals.get(selected_view, "").strip()
                if val:
                    extra_hf.append(HeaderFooterItem(page_index=1, position="header", text=val))
            for f_vals in dual.footers.values():
                val = f_vals.get(selected_view, "").strip()
                if val:
                    extra_hf.append(HeaderFooterItem(page_index=1, position="footer", text=val))

            # Build stitched representation directly from DOCX paragraphs (no page breaks)
            para_records: list[tuple[str, int, int, int]] = []
            cursor = 0
            for idx, p in enumerate(chosen_paras):
                if idx > 0:
                    cursor += 1
                para_records.append((p.text, cursor, cursor + len(p.text), 1))
                cursor += len(p.text)
            stitched = StitchedDocument(
                body_text=body_text,
                paragraphs=para_records,
                header_footer_items=extra_hf,
                page_spans=[(1, 0, len(body_text))] if body_text else [],
            )
            if scope_key not in committed_scopes:
                self.writer.commit_work_item(
                    job_id=job_id,
                    run_epoch=run_epoch,
                    stage="EXTRACT",
                    scope_key=scope_key,
                    config_digest=config_digest,
                    pipeline_digest=DOCX_ADAPTER_VERSION,
                    event_payload={"input_id": input_id, "view": selected_view},
                )
            _maybe_interrupt()

        elif is_image:
            # 纯视觉模式：优先复用同域视觉提取缓存，未命中再解码帧并落盘视觉特征，不启动 MinerU。
            single_frame_fmt = fmt in ("jpg", "jpeg", "png", "webp")
            cached_single = None
            if single_frame_fmt and not scope.get("pages"):
                nk1 = build_native_key(
                    domain_id=domain_id,
                    blob_id=blob_id,
                    unit_locator="frame:1",
                    adapter_digest=IMAGE_ADAPTER_VERSION,
                    view="default",
                    render_policy_digest=render_policy_digest,
                )
                hit = self.writer.lookup_extraction(domain_id=domain_id, native_key=nk1)
                if hit is not None:
                    geom = json.loads(hit["geometry_json"] or "{}")
                    prev = geom.get("preview_relpath")
                    if prev and (self.store.data_root / prev).is_file() and "visual_page" in geom:
                        cached_single = (hit, geom)

            if cached_single is not None:
                hit, geom = cached_single
                selected_units = 1
                visuals[1] = VisualPage(**geom["visual_page"])
                extraction_ids[1] = str(hit["extraction_id"])
                if hit["status"] == "CHECKED" and not hit["gap_reason"]:
                    fully_checked_units = 1
                elif hit["gap_reason"]:
                    gaps.append(
                        {"input_id": input_id, "page": 1, "channel": "visual", "reason": str(hit["gap_reason"])}
                    )
                scope_key = f"{input_id}:frame:1"
                if scope_key not in committed_scopes:
                    self.writer.commit_work_item(
                        job_id=job_id,
                        run_epoch=run_epoch,
                        stage="EXTRACT",
                        scope_key=scope_key,
                        config_digest=config_digest,
                        pipeline_digest="extraction_cache_hit",
                        elapsed_ms=0.0,
                        event_payload={"input_id": input_id, "frame": 1, "cache_hit": True},
                    )
                _maybe_interrupt()
            else:
                img_doc = load_image_frames(file_path)
                selected_frames = set(_parse_page_scope(scope, img_doc.frame_count))
                selected_units = max(len(selected_frames), 1)
                for g in img_doc.gaps:
                    if g.get("frame") and g["frame"] not in selected_frames:
                        continue
                    gaps.append(
                        {"input_id": input_id, "page": g.get("frame"), "channel": "visual", "reason": g["reason"]}
                    )
                for frame in img_doc.frames:
                    fno = frame.frame_index
                    if fno not in selected_frames:
                        continue
                    scope_key = f"{input_id}:frame:{fno}"
                    native_key = build_native_key(
                        domain_id=domain_id,
                        blob_id=blob_id,
                        unit_locator=f"frame:{fno}",
                        adapter_digest=IMAGE_ADAPTER_VERSION,
                        view="default",
                        render_policy_digest=render_policy_digest,
                    )
                    cached_ext = self.writer.lookup_extraction(domain_id=domain_id, native_key=native_key)
                    if cached_ext is not None:
                        geom = json.loads(cached_ext["geometry_json"] or "{}")
                        prev = geom.get("preview_relpath")
                        if prev and (self.store.data_root / prev).is_file() and "visual_page" in geom:
                            visuals[fno] = VisualPage(**geom["visual_page"])
                            extraction_ids[fno] = str(cached_ext["extraction_id"])
                            if cached_ext["status"] == "CHECKED" and not cached_ext["gap_reason"]:
                                fully_checked_units += 1
                            if scope_key not in committed_scopes:
                                self.writer.commit_work_item(
                                    job_id=job_id,
                                    run_epoch=run_epoch,
                                    stage="EXTRACT",
                                    scope_key=scope_key,
                                    config_digest=config_digest,
                                    pipeline_digest="extraction_cache_hit",
                                    elapsed_ms=0.0,
                                    event_payload={"input_id": input_id, "frame": fno, "cache_hit": True},
                                )
                            _maybe_interrupt()
                            continue

                    unit_id = self.writer.upsert_unit(
                        blob_id=blob_id,
                        enumerator_version=IMAGE_ADAPTER_VERSION,
                        unit_kind="image_frame",
                        unit_index=fno,
                        unit_locator=f"frame:{fno}",
                    )
                    if frame.image_rgb is None:
                        continue
                    page = store_page(self.store, domain_id, blob_id, fno, frame.image_rgb, algorithm)
                    visuals[fno] = page
                    ext_id = self.writer.save_extraction(
                        domain_id=domain_id,
                        unit_id=unit_id,
                        native_key=native_key,
                        adapter_digest=IMAGE_ADAPTER_VERSION,
                        view="default",
                        render_policy_digest=render_policy_digest,
                        source_kind="native_verified",
                        inline_text="",
                        status="NEEDS_REVIEW" if frame.gap_reason else frame.status,
                        geometry={
                            "preview_relpath": page.path,
                            "visual_page": asdict(page),
                            "display_width": page.width,
                            "display_height": page.height,
                        },
                        gap_reason=frame.gap_reason,
                    )
                    extraction_ids[fno] = ext_id
                    if frame.status == "CHECKED" and not frame.gap_reason:
                        fully_checked_units += 1
                    if scope_key not in committed_scopes:
                        self.writer.commit_work_item(
                            job_id=job_id,
                            run_epoch=run_epoch,
                            stage="EXTRACT",
                            scope_key=scope_key,
                            config_digest=config_digest,
                            pipeline_digest=IMAGE_ADAPTER_VERSION,
                            event_payload={"input_id": input_id, "frame": fno, "visual_only": True},
                        )
                    _maybe_interrupt()
            stitched = StitchedDocument("", [], [], [])

        elif fmt in ("txt", "md", "markdown", "csv"):
            selected_units = 1
            scope_key = f"{input_id}:text:1"
            tdoc = load_text_document(file_path, format_hint=fmt)
            unit_id = self.writer.upsert_unit(
                blob_id=blob_id,
                enumerator_version=TEXT_ADAPTER_VERSION,
                unit_kind="text_file",
                unit_index=1,
                unit_locator="file:1",
            )
            native_key = build_native_key(
                domain_id=domain_id,
                blob_id=blob_id,
                unit_locator="file:1",
                adapter_digest=TEXT_ADAPTER_VERSION,
                view="default",
                render_policy_digest=render_policy_digest,
            )
            t_status = "NEEDS_REVIEW" if tdoc.gaps else "CHECKED"
            t_geom: dict[str, Any] = {}
            if fmt == "csv" and tdoc.csv_records:
                csv_grid = build_grid_from_csv(str(inp["display_name"]), tdoc.csv_records)
                table_sheets.append(csv_grid)
                t_geom["table_sheet"] = csv_grid.to_dict()
            ext_id = self.writer.save_extraction(
                domain_id=domain_id,
                unit_id=unit_id,
                native_key=native_key,
                adapter_digest=TEXT_ADAPTER_VERSION,
                view="default",
                render_policy_digest=render_policy_digest,
                source_kind="native_fast_path",
                inline_text=tdoc.full_text,
                status=t_status,
                geometry=t_geom,
                gap_reason=tdoc.gaps[0]["reason"] if tdoc.gaps else None,
            )
            extraction_ids[1] = ext_id
            for g in tdoc.gaps:
                gaps.append({"input_id": input_id, "page": 1, "channel": "text", "reason": g["reason"]})
            if not tdoc.gaps:
                fully_checked_units = 1
            stitched = build_plain_stitched_document([PageTextUnit(page_index=1, text=tdoc.full_text)])
            if scope_key not in committed_scopes:
                self.writer.commit_work_item(
                    job_id=job_id,
                    run_epoch=run_epoch,
                    stage="EXTRACT",
                    scope_key=scope_key,
                    config_digest=config_digest,
                    pipeline_digest=TEXT_ADAPTER_VERSION,
                    event_payload={"input_id": input_id, "encoding": tdoc.encoding},
                )
            _maybe_interrupt()

        elif fmt == "xlsx":
            xdoc = extract_xlsx_workbook(file_path, include_hidden_sheets=True)
            selected_units = max(len(xdoc.sheets), 1)
            sheet_pages: list[PageTextUnit] = []
            for sheet in xdoc.sheets:
                s_idx = sheet.sheet_index
                scope_key = f"{input_id}:sheet:{s_idx}"
                unit_id = self.writer.upsert_unit(
                    blob_id=blob_id,
                    enumerator_version=XLSX_ADAPTER_VERSION,
                    unit_kind="sheet",
                    unit_index=s_idx,
                    unit_locator=f"sheet:{sheet.title}",
                    metadata={"state": sheet.sheet_state, "merged": sheet.merged_ranges},
                )
                sheet_text = "\n".join(sheet.value_text_lines)
                s_status = "NEEDS_REVIEW" if sheet.gaps else "CHECKED"
                native_key = build_native_key(
                    domain_id=domain_id,
                    blob_id=blob_id,
                    unit_locator=f"sheet:{sheet.title}",
                    adapter_digest=XLSX_ADAPTER_VERSION,
                    view="default",
                    render_policy_digest=render_policy_digest,
                )
                sheet_grid = build_grid_from_xlsx_sheet(sheet)
                table_sheets.append(sheet_grid)
                ext_id = self.writer.save_extraction(
                    domain_id=domain_id,
                    unit_id=unit_id,
                    native_key=native_key,
                    adapter_digest=XLSX_ADAPTER_VERSION,
                    view="default",
                    render_policy_digest=render_policy_digest,
                    source_kind="native_fast_path",
                    inline_text=sheet_text,
                    status=s_status,
                    geometry={"table_sheet": sheet_grid.to_dict()},
                    gap_reason=sheet.gaps[0]["reason"] if sheet.gaps else None,
                )
                extraction_ids[s_idx] = ext_id
                sheet_pages.append(PageTextUnit(page_index=s_idx, text=sheet_text))
                if not sheet.gaps:
                    fully_checked_units += 1
                for g in sheet.gaps:
                    gaps.append({"input_id": input_id, "page": s_idx, "channel": "text", "reason": g["reason"]})
                if scope_key not in committed_scopes:
                    self.writer.commit_work_item(
                        job_id=job_id,
                        run_epoch=run_epoch,
                        stage="EXTRACT",
                        scope_key=scope_key,
                        config_digest=config_digest,
                        pipeline_digest=XLSX_ADAPTER_VERSION,
                        event_payload={"input_id": input_id, "sheet": sheet.title},
                    )
                _maybe_interrupt()
            stitched = build_plain_stitched_document(sheet_pages)

        elif fmt == "pptx":
            pdoc = extract_pptx_presentation(file_path, include_hidden_slides=True, include_notes=True)
            selected_units = max(len(pdoc.slides), 1)
            slide_pages: list[PageTextUnit] = []
            for slide in pdoc.slides:
                s_idx = slide.slide_index
                scope_key = f"{input_id}:slide:{s_idx}"
                unit_id = self.writer.upsert_unit(
                    blob_id=blob_id,
                    enumerator_version=PPTX_ADAPTER_VERSION,
                    unit_kind="slide",
                    unit_index=s_idx,
                    unit_locator=f"slide:{s_idx}",
                    metadata={"is_hidden": slide.is_hidden},
                )
                s_text = slide.combined_text
                s_status = "NEEDS_REVIEW" if slide.gaps else "CHECKED"
                native_key = build_native_key(
                    domain_id=domain_id,
                    blob_id=blob_id,
                    unit_locator=f"slide:{s_idx}",
                    adapter_digest=PPTX_ADAPTER_VERSION,
                    view="default",
                    render_policy_digest=render_policy_digest,
                )
                ext_id = self.writer.save_extraction(
                    domain_id=domain_id,
                    unit_id=unit_id,
                    native_key=native_key,
                    adapter_digest=PPTX_ADAPTER_VERSION,
                    view="default",
                    render_policy_digest=render_policy_digest,
                    source_kind="native_fast_path",
                    inline_text=s_text,
                    status=s_status,
                    gap_reason=slide.gaps[0]["reason"] if slide.gaps else None,
                )
                extraction_ids[s_idx] = ext_id
                slide_pages.append(PageTextUnit(page_index=s_idx, text=s_text))
                if not slide.gaps:
                    fully_checked_units += 1
                for g in slide.gaps:
                    gaps.append({"input_id": input_id, "page": s_idx, "channel": "text", "reason": g["reason"]})
                if scope_key not in committed_scopes:
                    self.writer.commit_work_item(
                        job_id=job_id,
                        run_epoch=run_epoch,
                        stage="EXTRACT",
                        scope_key=scope_key,
                        config_digest=config_digest,
                        pipeline_digest=PPTX_ADAPTER_VERSION,
                        event_payload={"input_id": input_id, "slide": s_idx},
                    )
                _maybe_interrupt()
            stitched = build_plain_stitched_document(slide_pages)

        else:
            selected_units = 1
            gaps.append(
                {
                    "input_id": input_id,
                    "page": None,
                    "channel": "text",
                    "reason": f"UNSUPPORTED_FORMAT:{fmt}",
                }
            )
            stitched = StitchedDocument(body_text="", paragraphs=[], header_footer_items=[], page_spans=[])

        return ExtractedInputDoc(
            input_id=input_id,
            project_file_id=inp.get("project_file_id"),
            role=str(inp["role"]),
            display_name=str(inp["display_name"]),
            detected_format=fmt,
            selected_units=selected_units,
            fully_checked_units=fully_checked_units,
            stitched=stitched,
            visuals=visuals,
            extraction_ids=extraction_ids,
            table_sheets=table_sheets,
            gaps=gaps,
            backend={},
        )

    def start(self) -> None:
        for job_id in self.writer.recover_jobs():
            self.submit(job_id)

    def submit(self, job_id: str) -> None:
        with self.writer._lock:
            if self._pool is None:
                self._pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="veridiff")
            self._pool.submit(self.execute_job, job_id)

    def stop(self) -> None:
        if self._pool is not None:
            self._pool.shutdown(wait=True, cancel_futures=True)
            self._pool = None
        mineru.close_worker()

    def execute_job(self, job_id: str, *, interrupt_after_units: int | None = None) -> str | None:
        # 同步和后台入口共享 OCR 工作者和串行 PDF 提取器，取消无需等待此锁。
        with self._execution_lock:
            with self.db.read_connection() as conn:
                queued = conn.execute(
                    "SELECT run_epoch FROM jobs WHERE job_id = ? AND status = 'QUEUED'", (job_id,)
                ).fetchone()
            if queued is None:
                return None
            epoch = int(queued["run_epoch"])
            try:
                self.writer.advance_job(job_id, epoch, "EXTRACT")
                job, domain_id, inputs = self._load_job_context(job_id)
                if job["status"] != "RUNNING" or job["run_epoch"] != epoch:
                    return None
                return self._run(job, domain_id, inputs, interrupt_after_units)
            except EpochMismatchError:
                return None
            except Exception as exc:  # noqa: BLE001 - 各格式适配器的异常必须在任务边界统一收尾。
                self.writer.fail_job(job_id, epoch, exc)
                return None

    def _run(
        self, job: dict[str, Any], domain_id: str, inputs: list[dict[str, Any]],
        interrupt_after_units: int | None,
    ) -> str | None:
        job_id = str(job["job_id"])
        run_epoch = int(job["run_epoch"])
        config = json.loads(job["frozen_config_json"] or "{}")
        config_digest = str(job["config_digest"])
        required_channels: list[str] = json.loads(job["required_channels_json"] or '["text"]')
        compare_mode = str(job["compare_mode"])

        committed_extract = self.writer.get_committed_work_scopes(job_id, "EXTRACT")
        interrupt_counter = [interrupt_after_units] if interrupt_after_units is not None else None

        extracted: list[ExtractedInputDoc] = []
        for inp in inputs:
            ex = self._extract_input(
                job_id=job_id,
                run_epoch=run_epoch,
                domain_id=domain_id,
                config=config,
                config_digest=config_digest,
                required_channels=required_channels,
                inp=inp,
                committed_scopes=committed_extract,
                interrupt_counter=interrupt_counter,
            )
            extracted.append(ex)

        self.writer.advance_job(job_id, run_epoch, "MATCH")
        all_gaps = [gap for doc in extracted if doc.role != "exclude" for gap in doc.gaps]
        total_selected = sum(doc.selected_units for doc in extracted if doc.role != "exclude")
        pairs_payload: list[dict[str, Any]] = []
        summary_payload: dict[str, Any] = {
            "compare_mode": compare_mode,
            "unpaired_old": [], "unpaired_new": [], "pending_pairings": [],
            "metadata_clues": [], "shared_groups": [],
        }
        matching_cfg = config.get("matching") or {}
        job_mode = "diff" if compare_mode in ("pair_diff", "folder_pair_diff") else "similarity"
        pruned_pure_visual = False
        comparable_pairs_exist = False
        if job_mode == "diff":
            if compare_mode == "pair_diff":
                refs = [e for e in extracted if e.role == "reference"]
                targs = [e for e in extracted if e.role == "target"]
                if len(refs) != 1 or len(targs) != 1:
                    raise ValueError("找异需要一份基准与一份目标文件")
                pairs = [(refs[0], targs[0], {})]
            else:
                pairs = self._folder_pairs(job, extracted, summary_payload, all_gaps)

            for index, (a, b, metrics) in enumerate(pairs, 1):
                prefix = f"{job_id}_d{index}"
                evidence = []
                if set(required_channels).intersection({"text", "critical_fields", "header_footer"}):
                    diff = diff_stitched_documents(
                        a.stitched, b.stitched, input_a_id=a.input_id, input_b_id=b.input_id,
                        channels=required_channels,
                        detect_moves=matching_cfg.get("detect_moves", True),
                        diff_inside_moves=matching_cfg.get("diff_inside_moves", True),
                    )
                    metrics.update(unique_events=diff.unique_event_counts, ambiguous_move_count=diff.ambiguous_move_count)
                    for item in diff.evidence:
                        record = item.to_dict()
                        record["evidence_id"] = f"{prefix}_{item.evidence_id}"
                        if item.parent_evidence_id:
                            record["parent_evidence_id"] = f"{prefix}_{item.parent_evidence_id}"
                        evidence.append(record)
                pairs_payload.append(self._make_pair(a, b, evidence, metrics, prefix, config, required_channels))
        else:
            if compare_mode == "corpus_search":
                summary_payload["corpus_version_id"] = job.get("corpus_version_id")
                summary_payload["retrieval_strategy"] = "exact_winnowing_full_scan"
            use_body = bool({"text", "critical_fields"}.intersection(required_channels))
            vis_cfg = config.get("visual") or {}
            vis_algo = str(vis_cfg.get("candidate_algorithm", "pdq256"))
            active_docs = [d for d in extracted if d.role != "exclude"]
            target_docs = [d for d in active_docs if d.role == "target"]
            ref_docs = [d for d in active_docs if d.role == "reference"]
            by_id = {ex.input_id: ex for ex in extracted}

            indexed_visual_pairs: dict[tuple[str, str], list[tuple[int, int]]] | None = None
            pruned_pure_visual = False
            comparable_pairs_exist = False

            if "visual" in required_channels and vis_algo in ("pdq256", "pdq256_dihedral"):
                max_dist = int(vis_cfg.get("pdq_distance_threshold", 16))
                vis_index = VisualHashIndex(max_distance=max_dist)
                if compare_mode == "all_to_all":
                    comparable_pairs_exist = len(target_docs) >= 2
                    doc_order = {d.input_id: idx for idx, d in enumerate(target_docs)}
                    for d in target_docs:
                        for pno, vp in sorted(d.visuals.items()):
                            vis_index.add(
                                doc_id=d.input_id,
                                page_index=pno,
                                width=vp.width,
                                height=vp.height,
                                digest=vp.digest,
                                thumbnail_digest=vp.thumbnail_digest,
                                pdq_hex=vp.pdq,
                                quality=vp.quality,
                                candidates=vp.candidates,
                                is_blank=vp.is_blank,
                            )
                    indexed_visual_pairs, vis_stats = vis_index.find_all_to_all_pairs(doc_order=doc_order)
                else:
                    comparable_pairs_exist = bool(ref_docs and target_docs)
                    for d in ref_docs:
                        for pno, vp in sorted(d.visuals.items()):
                            vis_index.add(
                                doc_id=d.input_id,
                                page_index=pno,
                                width=vp.width,
                                height=vp.height,
                                digest=vp.digest,
                                thumbnail_digest=vp.thumbnail_digest,
                                pdq_hex=vp.pdq,
                                quality=vp.quality,
                                candidates=vp.candidates,
                                is_blank=vp.is_blank,
                            )
                    query_entries: list[IndexedVisualEntry] = []
                    q_seq = 0
                    for d in target_docs:
                        for pno, vp in sorted(d.visuals.items()):
                            query_entries.append(
                                IndexedVisualEntry(
                                    entry_id=q_seq,
                                    doc_id=d.input_id,
                                    page_index=pno,
                                    width=vp.width,
                                    height=vp.height,
                                    digest=vp.digest,
                                    thumbnail_digest=vp.thumbnail_digest,
                                    pdq_int=int(vp.pdq, 16),
                                    quality=vp.quality,
                                    variants=tuple((k, int(v, 16)) for k, v in vp.candidates.items()),
                                    is_blank=vp.is_blank,
                                )
                            )
                            q_seq += 1
                    indexed_visual_pairs, vis_stats = vis_index.find_one_to_many_pairs(query_entries)

                summary_payload["visual_index_stats"] = vis_stats.to_dict()
                prune_threshold = int(vis_cfg.get("index_pair_pruning_threshold", 24))
                pure_visual = set(required_channels) == {"visual"}
                if pure_visual and len(active_docs) > prune_threshold:
                    pruned_pure_visual = True
                    summary_payload["retrieval_strategy"] = f"mih_{vis_stats.strategy}_pruned"
                    # Emit gaps for any input missing visual baseline (never silently dropped)
                    missing_vis_docs = [d for d in active_docs if not d.visuals]
                    for d in missing_vis_docs:
                        all_gaps.append(
                            {
                                "input_id": d.input_id,
                                "page": None,
                                "channel": "visual",
                                "reason": "MISSING_VISUAL_BASELINE_CROSS_FORMAT",
                            }
                        )
                    for (doc_a_id, doc_b_id), page_pairs in sorted(indexed_visual_pairs.items()):
                        a, b = by_id[doc_a_id], by_id[doc_b_id]
                        prefix = f"{job_id}_sim_{doc_a_id}_{doc_b_id}"
                        pairs_payload.append(
                            self._make_pair(
                                a, b, [], {}, prefix, config, required_channels,
                                candidate_visual_pairs=page_pairs,
                            )
                        )
                elif pure_visual:
                    summary_payload["retrieval_strategy"] = f"mih_{vis_stats.strategy}"

            if not pruned_pure_visual:
                sim_res = run_similarity_analysis(
                    [SimilarityDocInput(
                        doc_id=doc.input_id, role=doc.role,
                        text=doc.stitched.body_text if use_body else "",
                        utf16=doc.stitched.utf16 if use_body else None,
                        unit_spans=doc.stitched.page_spans,
                        barriers=doc.stitched.barriers if use_body else [],
                    ) for doc in extracted],
                    compare_mode="one_to_many" if compare_mode == "corpus_search" else compare_mode,
                    exclude_phrases=config.get("exclude_phrases") or [],
                    template_exclusion=matching_cfg.get("template_exclusion", True),
                    min_match_chars=matching_cfg.get("min_match_chars", 25),
                )
                summary_payload["shared_groups"] = [
                    {"snippet": g.snippet, "doc_ids": g.doc_ids, "df": g.df, "idf_weight": g.idf_weight}
                    for g in sim_res.shared_groups
                ]
                for pr in sim_res.pairs:
                    a, b = by_id[pr.doc_a_id], by_id[pr.doc_b_id]
                    prefix = f"{job_id}_sim_{pr.doc_a_id}_{pr.doc_b_id}"
                    evidence = [
                        {
                            "evidence_id": f"{prefix}_{idx}", "event_id": f"sim_{idx}",
                            "channel": "text", "evidence_type": m.match_type,
                            "old_text": m.text_a, "new_text": m.text_b,
                            "explanation": f"已核实原文匹配，共 {len(m.text_a)} 字符",
                            "anchors": _match_anchors(a, "A", m.a_start, m.a_end)
                                       + _match_anchors(b, "B", m.b_start, m.b_end),
                        }
                        for idx, m in enumerate(pr.matches, start=1) if "text" in required_channels
                    ]
                    left = _exact_items(a, "A", required_channels, pr.template_excluded_a)
                    right = _exact_items(b, "B", required_channels, pr.template_excluded_b)
                    for idx, key in enumerate(sorted(left.keys() & right.keys()), 1):
                        channel, name, raw = key
                        evidence.append({
                            "evidence_id": f"{prefix}_item_{idx}", "event_id": f"item_{idx}",
                            "channel": channel, "evidence_type": "MATCH_EXACT", "field_name": name,
                            "old_text": raw, "new_text": raw, "anchors": left[key] + right[key],
                            "explanation": "已核实关键字段原文相同" if channel == "critical_fields" else "已核实页眉或页脚原文相同",
                        })
                    metrics = {
                        "after_deduction": pr.metrics_after_deduction.to_dict(),
                        "before_deduction": pr.metrics_before_deduction.to_dict(),
                        "template_excluded_a": pr.template_excluded_a,
                        "template_excluded_b": pr.template_excluded_b,
                        "truncated_postings": pr.truncated_postings,
                    }
                    # Use pre-recalled MIH page pairs when large multi-page docs; small 1-page batches keep exact matrix scores
                    cand_pages: list[tuple[int, int]] | None = None
                    if indexed_visual_pairs is not None and len(a.visuals) * len(b.visuals) >= 64:
                        cand_pages = indexed_visual_pairs.get((a.input_id, b.input_id), [])
                    pairs_payload.append(
                        self._make_pair(
                            a, b, evidence, metrics, prefix, config, required_channels,
                            candidate_visual_pairs=cand_pages,
                        )
                    )

            if "visual" in required_channels:
                clusters = build_visual_clusters(pairs_payload)
                summary_payload["visual_clusters"] = clusters
                if "visual_index_stats" in summary_payload:
                    summary_payload["visual_index_stats"]["cluster_count"] = len(clusters)

        if not pairs_payload and not (pruned_pure_visual and comparable_pairs_exist):
            all_gaps.append({"input_id": None, "page": None, "channel": required_channels[0], "reason": "NO_COMPARABLE_PAIRS"})
        for pair in pairs_payload:
            all_gaps.extend(pair["gaps"])
        all_gaps = list({json.dumps(g, sort_keys=True): g for g in all_gaps}.values())
        has_checked_scope = bool(pairs_payload) or (pruned_pure_visual and comparable_pairs_exist)
        total_checked = _checked_units(extracted, all_gaps) if has_checked_scope else 0
        overall_cov, overall_out = determine_outcome_and_coverage(
            mode=job_mode, availability="FINAL", selected_units=total_selected,
            fully_checked_units=total_checked,
            has_verified_findings=any(p["outcome"] in ("CHANGES_FOUND", "MATCHES_FOUND") for p in pairs_payload),
            gaps=all_gaps,
            has_unresolved_ambiguity=any(p["metrics"].get("ambiguous_move_count") for p in pairs_payload),
            has_conclusion_affecting_truncation=any(p["metrics"].get("truncated_postings") for p in pairs_payload),
        )

        backends = [doc.backend for doc in extracted if doc.backend]
        if backends:
            primary_backend = dict(
                next((b for b in backends if b.get("provider")), backends[0])
            )
            if any("native_fast_path_pages" in b for b in backends):
                primary_backend["native_fast_path_pages"] = sum(
                    int(b.get("native_fast_path_pages") or 0) for b in backends
                )
                primary_backend["mineru_pages"] = sum(
                    int(b.get("mineru_pages") or 0) for b in backends
                )
        else:
            primary_backend = {"ocr_engine": "none"}

        self.writer.advance_job(job_id, run_epoch, "FINALIZE")
        result_id = self.writer.freeze_result(
            job_id=job_id,
            project_id=str(job["project_id"]),
            run_epoch=run_epoch,
            coverage=overall_cov,
            outcome=overall_out,
            selected_units=total_selected,
            fully_checked_units=total_checked,
            gaps=all_gaps,
            summary=summary_payload,
            pairs=pairs_payload,
            unit_extractions={doc.input_id: doc.extraction_ids for doc in extracted},
            actual_backend=primary_backend,
        )
        self.writer.append_job_event(
            job_id=job_id,
            run_epoch=run_epoch,
            stage="FINALIZE",
            event_type="RESULT_FROZEN",
            payload={"result_id": result_id, "coverage": overall_cov, "outcome": overall_out},
        )
        return result_id

    def _folder_pairs(
        self, job: dict[str, Any], docs: list[ExtractedInputDoc],
        summary: dict[str, Any], gaps: list[dict[str, Any]],
    ) -> list[tuple[ExtractedInputDoc, ExtractedInputDoc, dict[str, Any]]]:
        snapshot = load_pairing_snapshot(self.db, job["project_id"], job["pairing_version"])
        for key in ("pairing_version", "unpaired_old", "unpaired_new", "pending_pairings"):
            summary[key] = snapshot[key]
        files = {doc.project_file_id: doc for doc in docs if doc.role != "exclude"}
        for pending in snapshot["pending_pairings"]:
            for side in ("old_file_id", "new_file_id"):
                doc = files.get(pending[side])
                gaps.append({
                    "input_id": doc.input_id if doc else pending[side], "page": None, "channel": "text",
                    "reason": f"PENDING_FOLDER_PAIRING:{pending['old_relpath']}->{pending['new_relpath']}",
                })
        pairs = []
        for pair in snapshot["confirmed"]:
            a, b = files.get(pair["old_file_id"]), files.get(pair["new_file_id"])
            if a is None or b is None:
                gaps.append({"input_id": a.input_id if a else b.input_id if b else None, "page": None,
                             "channel": "text", "reason": "CONFIRMED_PAIR_INPUT_MISSING_FROM_JOB"})
                continue
            pairs.append((a, b, {key: pair[key] for key in ("old_relpath", "new_relpath")}))
        covered = {doc.input_id for a, b, _ in pairs for doc in (a, b)}
        unresolved = {g["input_id"] for g in gaps if g["page"] is None}
        for doc in files.values():
            if doc.input_id not in covered | unresolved:
                gaps.append({"input_id": doc.input_id, "page": None, "channel": "text",
                             "reason": "UNPAIRED_FOLDER_INPUT"})
        return pairs

    def _make_pair(
        self, a: ExtractedInputDoc, b: ExtractedInputDoc, evidence: list[dict[str, Any]],
        metrics: dict[str, Any], prefix: str, config: dict[str, Any], channels: list[str],
        *, candidate_visual_pairs: list[tuple[int, int]] | None = None,
    ) -> dict[str, Any]:
        gaps = a.gaps + b.gaps
        mode = config["compare_mode"]
        similarity = mode not in ("pair_diff", "folder_pair_diff")
        if "visual" in channels:
            visual, missing, visual_summary = compare_pages_detailed(
                self.store, a.visuals, b.visuals, a.input_id, b.input_id, prefix,
                similarity=similarity, config=config["visual"],
                candidate_page_pairs=candidate_visual_pairs,
            )
            gaps.extend(missing)
            evidence.extend(visual)
            metrics["visual_summary"] = visual_summary
        if "table" in channels and (a.table_sheets or b.table_sheets):
            tbl_ev, tbl_summary, _ = compare_table_sheets(
                a.table_sheets,
                b.table_sheets,
                input_a_id=a.input_id,
                input_b_id=b.input_id,
                prefix=prefix,
            )
            evidence.extend(tbl_ev)
            metrics["table_summary"] = tbl_summary
        elif a.table_sheets or b.table_sheets:
            _, tbl_summary, _ = compare_table_sheets(
                a.table_sheets,
                b.table_sheets,
                input_a_id=a.input_id,
                input_b_id=b.input_id,
                prefix=prefix,
            )
            metrics["table_summary"] = tbl_summary
        # 未接入的必检通道必须显式阻止否定结论。
        supported = {"text", "visual", "header_footer", "critical_fields", "table"}
        for channel in sorted(set(channels) - supported):
            for doc in (a, b):
                gaps.append({"input_id": doc.input_id, "page": None, "channel": channel,
                             "reason": "CHANNEL_NOT_CHECKED"})
        checked = _checked_units([a, b], gaps)
        selected = a.selected_units + b.selected_units
        coverage, outcome = determine_outcome_and_coverage(
            mode="similarity" if similarity else "diff", availability="FINAL",
            selected_units=selected, fully_checked_units=checked,
            has_verified_findings=any(e["evidence_type"] != "NEEDS_REVIEW" for e in evidence),
            gaps=gaps, has_unresolved_ambiguity=bool(metrics.get("ambiguous_move_count")),
            has_conclusion_affecting_truncation=bool(metrics.get("truncated_postings")),
        )
        return {
            "input_a_id": a.input_id, "input_b_id": b.input_id, "is_undirected": mode == "all_to_all",
            "coverage": coverage, "outcome": outcome, "selected_units": selected,
            "fully_checked_units": checked, "metrics": metrics, "gaps": gaps, "evidence": evidence,
        }
