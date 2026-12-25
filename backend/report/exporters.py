"""Offline report snapshot & generators: interactive lazy HTML, JSON, and formula-safe CSV (§6.3 & A13)."""

from __future__ import annotations

import base64
import csv
import io
import json
import sqlite3
from dataclasses import dataclass
from typing import Any

import numpy as np
from PIL import Image

from backend.pipeline.table_compare import TableSheetGrid, compare_table_sheets
from backend.pipeline.visual import build_registered_visual_overlay, build_visual_diff_overlay
from backend.report.html_renderer import render_offline_html_report
from backend.storage.artifacts import ArtifactStore
from backend.storage.db import DatabaseManager, utc_now_iso

EXPORT_TEMPLATE_VERSION = "m2c_export_v2.0"
_FORMULA_PREFIXES = ("=", "+", "-", "@", "\t", "\r")
_MAX_REPORT_IMAGE_DIM = 1400
_MAX_CLUSTER_THUMB_DIM = 220
_MAX_TABLE_DIFFS_PER_SHEET = 300


@dataclass(frozen=True)
class ExportRedactionPolicy:
    reveal_text: bool = True
    reveal_metadata: bool = True
    reveal_comments: bool = True
    reveal_images: bool = True


def sanitize_csv_cell(value: Any) -> str:
    """Neutralize spreadsheet formula injection (=, +, -, @, tab, cr) per §6.3 & A13."""
    if value is None:
        return ""
    s = str(value)
    if s and s[0] in _FORMULA_PREFIXES:
        return "'" + s
    return s


def _encode_png_data_uri(raw_bytes: bytes, *, max_dim: int | None = None) -> str:
    """Encode PNG bytes as data URI, downscaling oversized pages cleanly to keep single-file reports snappy."""
    out_bytes = raw_bytes
    if max_dim is not None:
        try:
            with Image.open(io.BytesIO(raw_bytes)) as im:
                if max(im.size) > max_dim:
                    rgb = im.convert("RGB")
                    rgb.thumbnail((max_dim, max_dim), Image.Resampling.LANCZOS)
                    buf = io.BytesIO()
                    rgb.save(buf, format="PNG")
                    out_bytes = buf.getvalue()
        except OSError:
            out_bytes = raw_bytes
    return "data:image/png;base64," + base64.b64encode(out_bytes).decode("ascii")


def _build_visual_overlay_for_evidence(
    store: ArtifactStore, rel_a: str, rel_b: str
) -> tuple[str | None, str | None, dict[str, Any]]:
    """Compute crimson-highlighted visual diff overlay PNG for report embedding."""
    try:
        raw_a = store.read_relpath(rel_a)
        raw_b = store.read_relpath(rel_b)
        with Image.open(io.BytesIO(raw_a)) as im_a:
            arr_a = np.asarray(im_a.convert("RGB"), dtype=np.uint8)
        with Image.open(io.BytesIO(raw_b)) as im_b:
            arr_b = np.asarray(im_b.convert("RGB"), dtype=np.uint8)
    except OSError:
        return None, None, {}

    try:
        aligned_b_uri: str | None = None
        if arr_a.shape == arr_b.shape:
            res = build_visual_diff_overlay(arr_a, arr_b, tolerance=0)
            ov_bytes = bytes(res.pop("overlay_png_bytes"))  # type: ignore[arg-type]
        else:
            reg_res = build_registered_visual_overlay(arr_a, arr_b, tolerance=32)
            if reg_res is None:
                return None, None, {}
            ov_bytes = bytes(reg_res.pop("overlay_png_bytes"))  # type: ignore[arg-type]
            al_bytes = bytes(reg_res.pop("aligned_b_png_bytes"))  # type: ignore[arg-type]
            aligned_b_uri = _encode_png_data_uri(al_bytes, max_dim=_MAX_REPORT_IMAGE_DIM)
            res = reg_res
    except (OSError, ValueError):
        return None, None, {}

    changed_pixels = int(res.get("changed_pixels") or 0)
    if changed_pixels <= 0 and not res.get("resized_to_align"):
        return None, aligned_b_uri, {"changed_pixels": 0, "changed_ratio": 0.0}

    overlay_uri = _encode_png_data_uri(ov_bytes, max_dim=_MAX_REPORT_IMAGE_DIM)
    meta = {
        "changed_pixels": changed_pixels,
        "total_pixels": int(res.get("total_pixels") or 0),
        "changed_ratio": float(res.get("changed_ratio") or 0.0),
        "resized_to_align": bool(res.get("resized_to_align")),
    }
    return overlay_uri, aligned_b_uri, meta


def _load_frozen_sheets(
    conn: sqlite3.Connection, result_id: str, input_id: str
) -> list[TableSheetGrid]:
    rows = conn.execute(
        """
        SELECT ru.unit_index, e.geometry_json
        FROM result_units ru
        JOIN extractions e ON e.extraction_id = ru.extraction_id
        WHERE ru.result_id = ? AND ru.input_id = ?
        ORDER BY ru.unit_index;
        """,
        (result_id, input_id),
    ).fetchall()
    sheets: list[TableSheetGrid] = []
    for row in rows:
        geom = json.loads(row["geometry_json"] or "{}")
        raw_sheet = geom.get("table_sheet")
        if isinstance(raw_sheet, dict):
            sheets.append(TableSheetGrid.from_dict(raw_sheet))
    return sheets


def _build_pair_table_report(
    conn: sqlite3.Connection,
    result_id: str,
    pair_id: str,
    input_a_id: str,
    input_b_id: str,
    *,
    reveal_text: bool,
    reveal_metadata: bool,
) -> dict[str, Any] | None:
    """Build compact cell + formula dual-channel table diff report for a pair."""
    sheets_a = _load_frozen_sheets(conn, result_id, input_a_id)
    sheets_b = _load_frozen_sheets(conn, result_id, input_b_id)
    if not sheets_a and not sheets_b:
        return None

    _, tbl_summary, ui_sheets = compare_table_sheets(
        sheets_a,
        sheets_b,
        input_a_id=input_a_id,
        input_b_id=input_b_id,
        prefix=pair_id,
        align_mode="auto",
    )

    def _mask_val(val: Any) -> str | None:
        if val is None or val == "":
            return None
        return str(val) if reveal_text else "[REDACTED]"

    compact_sheets: list[dict[str, Any]] = []
    for idx, sh in enumerate(ui_sheets, start=1):
        diffs: list[dict[str, Any]] = []
        truncated = 0
        col_headers = sh.get("col_headers") or []
        key_col_idx = sh.get("key_col")
        key_col_label: str | None = None
        if isinstance(key_col_idx, int) and 1 <= key_col_idx <= len(col_headers):
            raw_hdr = str(col_headers[key_col_idx - 1])
            key_col_label = raw_hdr if (reveal_text and reveal_metadata) else f"列 {key_col_idx}"

        for row in sh.get("rows") or []:
            r_status = row.get("row_status")
            if r_status == "equal":
                continue
            if r_status in ("add", "del"):
                if len(diffs) >= _MAX_TABLE_DIFFS_PER_SHEET:
                    truncated += 1
                    continue
                side_key = "b" if r_status == "add" else "a"
                row_num = row.get("row_b") if r_status == "add" else row.get("row_a")
                preview_parts: list[str] = []
                for cell in row.get("cells") or []:
                    c_obj = cell.get(side_key)
                    if c_obj and c_obj.get("value"):
                        preview_parts.append(f"{cell.get('col_letter')}={c_obj.get('value')}")
                joined = " | ".join(preview_parts[:8]) + (" ..." if len(preview_parts) > 8 else "")
                diffs.append(
                    {
                        "coord": f"第 {row_num} 行",
                        "kind": "row_add" if r_status == "add" else "row_del",
                        "old_val": _mask_val(joined) if r_status == "del" else None,
                        "new_val": _mask_val(joined) if r_status == "add" else None,
                        "old_formula": None,
                        "new_formula": None,
                    }
                )
                continue

            for cell in row.get("cells") or []:
                c_status = cell.get("status")
                if c_status == "equal":
                    continue
                if len(diffs) >= _MAX_TABLE_DIFFS_PER_SHEET:
                    truncated += 1
                    continue
                ca = cell.get("a") or {}
                cb = cell.get("b") or {}
                coord_a = ca.get("coord") or f"{cell.get('col_letter')}{row.get('row_a')}"
                coord_b = cb.get("coord") or f"{cell.get('col_letter')}{row.get('row_b')}"
                coord = coord_a if coord_a == coord_b else f"{coord_a} ↔ {coord_b}"
                diffs.append(
                    {
                        "coord": coord,
                        "kind": c_status,
                        "old_val": _mask_val(ca.get("value")),
                        "new_val": _mask_val(cb.get("value")),
                        "old_formula": _mask_val(ca.get("formula")),
                        "new_formula": _mask_val(cb.get("formula")),
                    }
                )

        compact_sheets.append(
            {
                "title": str(sh.get("title") or f"Sheet{idx}") if reveal_metadata else f"Sheet_{idx}",
                "status": str(sh.get("status") or "equal"),
                "key_col_label": key_col_label,
                "stats": sh.get("stats") or {},
                "diffs": diffs,
                "truncated_count": truncated,
            }
        )

    summary_clean = dict(tbl_summary)
    if not reveal_metadata:
        summary_clean["sheets_only_a"] = [f"sheet_a_{i}" for i in range(1, len(summary_clean.get("sheets_only_a") or []) + 1)]
        summary_clean["sheets_only_b"] = [f"sheet_b_{i}" for i in range(1, len(summary_clean.get("sheets_only_b") or []) + 1)]

    return {
        "summary": summary_clean,
        "sheets": compact_sheets,
    }


def _hide_metadata(snapshot: dict[str, Any], input_label_map: dict[str, str]) -> None:
    """清除目录路径及缺口详情中的文件名，保留未核数量与来源单元。"""
    summary = snapshot["summary"]
    summary["metadata_clues"] = []
    summary["input_metadata"] = {}
    for name in ("pending_pairings", "unpaired_old", "unpaired_new"):
        for entry in summary.get(name, []):
            for key in ("original_relpath", "display_name", "old_relpath", "new_relpath"):
                entry.pop(key, None)
    for cluster in summary.get("visual_clusters") or []:
        for mem in cluster.get("members") or []:
            iid = str(mem.get("input_id") or "")
            mem["display_name"] = input_label_map.get(iid, "input_redacted")
    for pair in snapshot["pairs"]:
        for key in ("old_relpath", "new_relpath"):
            pair["metrics"].pop(key, None)
    for record in (snapshot, *snapshot["pairs"]):
        for gap in record["gaps"]:
            gap["reason"] = gap["reason"].partition(":")[0]
            gap.pop("annotation_layout_page", None)
            gap.pop("annotation_match_page", None)


def build_export_snapshot(
    db: DatabaseManager,
    store: ArtifactStore,
    *,
    project_id: str,
    result_id: str,
    redaction: ExportRedactionPolicy | None = None,
    extra_images: dict[str, bytes] | None = None,
) -> tuple[dict[str, Any], int]:
    """Freeze a disclosure-filtered snapshot for reporting, pinning review_cutoff_seq (§6.3)."""
    policy = redaction or ExportRedactionPolicy()
    with db.read_connection() as conn:
        res_row = conn.execute(
            "SELECT * FROM results WHERE result_id = ? AND project_id = ?;",
            (result_id, project_id),
        ).fetchone()
        if res_row is None:
            raise KeyError(f"Result {result_id} not found in project {project_id}")

        job_row = conn.execute("SELECT * FROM jobs WHERE job_id = ?;", (res_row["job_id"],)).fetchone()
        inputs_rows = conn.execute(
            "SELECT * FROM job_inputs WHERE job_id = ? ORDER BY created_at, input_id;",
            (res_row["job_id"],),
        ).fetchall()
        pair_rows = conn.execute(
            "SELECT * FROM pairs WHERE result_id = ? ORDER BY pair_id;",
            (result_id,),
        ).fetchall()

        input_label_map: dict[str, str] = {}
        for idx, ir in enumerate(inputs_rows, start=1):
            input_label_map[str(ir["input_id"])] = (
                str(ir["display_name"]) if policy.reveal_metadata else f"input_{idx}"
            )

        # Freeze review cutoff sequence = total review records on this result at export time
        cutoff_row = conn.execute(
            """
            SELECT COUNT(*) AS cnt
            FROM reviews r
            JOIN evidence e ON r.evidence_id = e.evidence_id
            JOIN pairs p ON e.pair_id = p.pair_id
            WHERE p.result_id = ?;
            """,
            (result_id,),
        ).fetchone()
        review_cutoff_seq = int(cutoff_row["cnt"]) if cutoff_row else 0

        pairs_out: list[dict[str, Any]] = []
        embedded_images: dict[str, str] = {}

        if policy.reveal_images and extra_images:
            for img_key, raw_bytes in extra_images.items():
                embedded_images[img_key] = _encode_png_data_uri(raw_bytes)

        total_evidence = 0
        confirmed_cnt = 0
        ignored_cnt = 0
        pending_cnt = 0
        by_channel: dict[str, int] = {}

        for prow in pair_rows:
            ev_rows = conn.execute(
                "SELECT * FROM evidence WHERE pair_id = ? ORDER BY created_at, evidence_id;",
                (prow["pair_id"],),
            ).fetchall()
            ev_list: list[dict[str, Any]] = []
            for erow in ev_rows:
                total_evidence += 1
                ch_name = str(erow["channel"])
                by_channel[ch_name] = by_channel.get(ch_name, 0) + 1
                r_stat = str(erow["review_status"])
                if r_stat == "CONFIRMED":
                    confirmed_cnt += 1
                elif r_stat == "IGNORED":
                    ignored_cnt += 1
                else:
                    pending_cnt += 1

                anc_rows = conn.execute(
                    "SELECT * FROM anchors WHERE evidence_id = ? ORDER BY seq_order;",
                    (erow["evidence_id"],),
                ).fetchall()
                rev_rows = conn.execute(
                    "SELECT * FROM reviews WHERE evidence_id = ? ORDER BY review_version;",
                    (erow["evidence_id"],),
                ).fetchall()

                src_info = json.loads(erow["source_info_json"] or "{}")
                img_keys: list[str] = []
                visual_compare: dict[str, Any] | None = None
                if policy.reveal_images:
                    rel_a = src_info.get("preview_a")
                    rel_b = src_info.get("preview_b")
                    for rel in (rel_a, rel_b):
                        if rel and str(rel) not in embedded_images:
                            try:
                                raw_img = store.read_relpath(str(rel))
                                embedded_images[str(rel)] = _encode_png_data_uri(
                                    raw_img, max_dim=_MAX_REPORT_IMAGE_DIM
                                )
                            except OSError:
                                continue
                        if rel and str(rel) in embedded_images:
                            img_keys.append(str(rel))

                    if rel_a and rel_b and str(rel_a) in embedded_images and str(rel_b) in embedded_images:
                        page_a = next((int(a["unit_index"]) for a in anc_rows if a["side"] == "A" and a["unit_index"]), 1)
                        page_b = next((int(a["unit_index"]) for a in anc_rows if a["side"] == "B" and a["unit_index"]), 1)
                        overlay_key: str | None = None
                        aligned_b_key: str | None = None
                        ov_meta: dict[str, Any] = {}
                        if erow["evidence_type"] in ("VISUAL_DIFF", "NEEDS_REVIEW", "MATCH_FUZZY"):
                            ov_uri, al_uri, ov_meta = _build_visual_overlay_for_evidence(
                                store, str(rel_a), str(rel_b)
                            )
                            if ov_uri:
                                overlay_key = f"overlay::{erow['evidence_id']}"
                                embedded_images[overlay_key] = ov_uri
                            if al_uri:
                                aligned_b_key = f"aligned_b::{erow['evidence_id']}"
                                embedded_images[aligned_b_key] = al_uri

                        visual_compare = {
                            "key_a": str(rel_a),
                            "key_b": str(rel_b),
                            "overlay_key": overlay_key,
                            "aligned_b_key": aligned_b_key,
                            "page_a": page_a,
                            "page_b": page_b,
                            "changed_pixels": ov_meta.get("changed_pixels", src_info.get("changed_pixels")),
                            "changed_ratio": ov_meta.get("changed_ratio"),
                            "pdq_distance": src_info.get("pdq_distance", src_info.get("distance")),
                            "visual_similarity": src_info.get("visual_similarity"),
                        }

                reviews_payload = []
                if policy.reveal_comments:
                    reviews_payload = [
                        {
                            "review_version": int(rr["review_version"]),
                            "operator_id": rr["operator_id"] if policy.reveal_metadata else "[REDACTED]",
                            "review_status": rr["review_status"],
                            "comment": rr["comment"],
                            "created_at": rr["created_at"],
                        }
                        for rr in rev_rows
                    ]

                ev_entry: dict[str, Any] = {
                    "evidence_id": erow["evidence_id"],
                    "event_id": erow["event_id"],
                    "parent_evidence_id": erow["parent_evidence_id"],
                    "channel": ch_name,
                    "type": erow["evidence_type"],
                    "field": erow["field_name"] if (policy.reveal_metadata or ch_name != "table") else "[REDACTED]",
                    "old": erow["old_text"] if policy.reveal_text else "[REDACTED]",
                    "new": erow["new_text"] if policy.reveal_text else "[REDACTED]",
                    "explanation": (
                        erow["explanation"]
                        if policy.reveal_text
                        else f"[{ch_name}:{erow['evidence_type']}] [REDACTED]"
                    ),
                    "review_status": r_stat,
                    "review_version": int(erow["review_version"]),
                    "reviews": reviews_payload,
                    "image_keys": img_keys,
                    "visual_compare": visual_compare,
                    "anchors": [
                        {
                            "anchor_id": a["anchor_id"],
                            "side": a["side"],
                            "input_id": a["input_id"],
                            "extraction_id": a["extraction_id"] if policy.reveal_metadata else None,
                            "unit_index": a["unit_index"],
                            "char_start": a["char_start"],
                            "char_end": a["char_end"],
                            "utf16_start": a["utf16_start"],
                            "utf16_end": a["utf16_end"],
                            "granularity": a["granularity"],
                            "polygon_json": a["polygon_json"],
                            "logical_path": a["logical_path"] if policy.reveal_metadata else None,
                        }
                        for a in anc_rows
                    ],
                }
                ev_list.append(ev_entry)

            table_report = _build_pair_table_report(
                conn,
                result_id,
                str(prow["pair_id"]),
                str(prow["input_a_id"]),
                str(prow["input_b_id"]),
                reveal_text=policy.reveal_text,
                reveal_metadata=policy.reveal_metadata,
            )

            pairs_out.append(
                {
                    "pair_id": prow["pair_id"],
                    "input_a_id": prow["input_a_id"],
                    "input_b_id": prow["input_b_id"],
                    "input_a_name": input_label_map.get(str(prow["input_a_id"]), str(prow["input_a_id"])),
                    "input_b_name": input_label_map.get(str(prow["input_b_id"]), str(prow["input_b_id"])),
                    "coverage": prow["coverage"],
                    "outcome": prow["outcome"],
                    "selected_units": int(prow["selected_units"]),
                    "fully_checked_units": int(prow["fully_checked_units"]),
                    "metrics": json.loads(prow["metrics_json"] or "{}"),
                    "gaps": json.loads(prow["gaps_json"] or "[]"),
                    "table_report": table_report,
                    "evidence": ev_list,
                }
            )

        summary_raw = json.loads(res_row["summary_json"] or "{}")
        if not policy.reveal_text:
            for group in summary_raw.get("shared_groups", []):
                group["snippet"] = "[REDACTED]"

        # Embed lightweight thumbnails for visual clusters when images are revealed
        if policy.reveal_images and summary_raw.get("visual_clusters"):
            for cluster in summary_raw["visual_clusters"]:
                for mem in cluster.get("members") or []:
                    iid = str(mem.get("input_id") or "")
                    if not iid:
                        continue
                    tkey = f"cluster_thumb::{iid}"
                    if tkey not in embedded_images:
                        urow = conn.execute(
                            """
                            SELECT e.geometry_json
                            FROM result_units ru
                            JOIN extractions e ON e.extraction_id = ru.extraction_id
                            WHERE ru.result_id = ? AND ru.input_id = ?
                            ORDER BY ru.unit_index ASC
                            LIMIT 1;
                            """,
                            (result_id, iid),
                        ).fetchone()
                        if urow:
                            geom = json.loads(urow["geometry_json"] or "{}")
                            prev = geom.get("preview_relpath")
                            if prev:
                                try:
                                    raw_thumb = store.read_relpath(str(prev))
                                    embedded_images[tkey] = _encode_png_data_uri(
                                        raw_thumb, max_dim=_MAX_CLUSTER_THUMB_DIM
                                    )
                                except OSError:
                                    pass
                    if tkey in embedded_images:
                        mem["thumbnail_key"] = tkey

        snapshot: dict[str, Any] = {
            "schema_version": 1,
            "template_version": EXPORT_TEMPLATE_VERSION,
            "exported_at": utc_now_iso(),
            "project_id": project_id,
            "job_id": res_row["job_id"],
            "result_id": res_row["result_id"],
            "result_version": int(res_row["result_version"]),
            "review_cutoff_seq": review_cutoff_seq,
            "compare_mode": job_row["compare_mode"] if job_row else "unknown",
            "profile_id": job_row["profile_id"] if job_row else "unknown",
            "quality_tier": job_row["quality_tier"] if job_row else "unknown",
            "availability": res_row["availability"],
            "coverage": res_row["coverage"],
            "outcome": res_row["outcome"],
            "selected_units": int(res_row["selected_units"]),
            "fully_checked_units": int(res_row["fully_checked_units"]),
            "review_stats": {
                "total_evidence": total_evidence,
                "confirmed": confirmed_cnt,
                "ignored": ignored_cnt,
                "pending": pending_cnt,
                "by_channel": by_channel,
            },
            "gaps": json.loads(res_row["gaps_json"] or "[]"),
            "summary": summary_raw,
            "actual_backend": json.loads(res_row["actual_backend_json"] or "{}"),
            "redaction": {
                "reveal_text": policy.reveal_text,
                "reveal_metadata": policy.reveal_metadata,
                "reveal_comments": policy.reveal_comments,
                "reveal_images": policy.reveal_images,
            },
            "inputs": [
                {
                    "input_id": ir["input_id"],
                    "role": ir["role"],
                    "display_name": input_label_map[str(ir["input_id"])],
                    "scope": json.loads(ir["scope_json"] or "{}") if policy.reveal_metadata else {},
                }
                for ir in inputs_rows
            ],
            "pairs": pairs_out,
            "images": embedded_images,
        }
        if not policy.reveal_metadata:
            _hide_metadata(snapshot, input_label_map)
        return snapshot, review_cutoff_seq


def render_json_report(snapshot: dict[str, Any]) -> bytes:
    """Render versioned JSON disclosure report (§6.3)."""
    return json.dumps(snapshot, ensure_ascii=False, indent=2).encode("utf-8")


def render_csv_report(snapshot: dict[str, Any]) -> bytes:
    """Render UTF-8-SIG formula-safe CSV evidence table (§6.3 & A13)."""
    buf = io.StringIO()
    writer = csv.writer(buf, quoting=csv.QUOTE_MINIMAL, lineterminator="\r\n")
    writer.writerow(
        [
            "result_id",
            "result_version",
            "review_cutoff_seq",
            "pair_id",
            "pair_coverage",
            "pair_outcome",
            "evidence_id",
            "event_id",
            "parent_evidence_id",
            "channel",
            "type",
            "field",
            "old",
            "new",
            "review_status",
            "explanation",
            "input_a_name",
            "input_b_name",
        ]
    )
    for pair in snapshot.get("pairs", []):
        a_name = pair.get("input_a_name") or pair.get("input_a_id")
        b_name = pair.get("input_b_name") or pair.get("input_b_id")
        for ev in pair.get("evidence", []):
            writer.writerow(
                [
                    sanitize_csv_cell(snapshot["result_id"]),
                    sanitize_csv_cell(snapshot["result_version"]),
                    sanitize_csv_cell(snapshot["review_cutoff_seq"]),
                    sanitize_csv_cell(pair["pair_id"]),
                    sanitize_csv_cell(pair["coverage"]),
                    sanitize_csv_cell(pair["outcome"]),
                    sanitize_csv_cell(ev["evidence_id"]),
                    sanitize_csv_cell(ev["event_id"]),
                    sanitize_csv_cell(ev.get("parent_evidence_id")),
                    sanitize_csv_cell(ev["channel"]),
                    sanitize_csv_cell(ev["type"]),
                    sanitize_csv_cell(ev.get("field")),
                    sanitize_csv_cell(ev.get("old")),
                    sanitize_csv_cell(ev.get("new")),
                    sanitize_csv_cell(ev["review_status"]),
                    sanitize_csv_cell(ev.get("explanation")),
                    sanitize_csv_cell(a_name),
                    sanitize_csv_cell(b_name),
                ]
            )
    return buf.getvalue().encode("utf-8-sig")


def render_lazy_html_report(snapshot: dict[str, Any]) -> bytes:
    """Render 100% offline self-contained interactive & print-ready HTML report (§6.3 & A13)."""
    return render_offline_html_report(snapshot)
