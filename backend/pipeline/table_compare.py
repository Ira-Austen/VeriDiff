"""Cell-level structured table comparison engine for XLSX, CSV, and verified tabular grids.

Supports:
- Sheet matching (exact name -> case-folded name -> positional fallback)
- Row alignment (explicit key column, auto-detected key column, or monotone sequence DP)
- Dual-channel cell comparison (cached/display value + formula channel, preserving UNKNOWN cache gaps)
- Both structured DiffEvidenceRecord generation (channel='table') and full grid payloads for the UI.
"""

from __future__ import annotations

import difflib
from dataclasses import dataclass, field
from typing import Any


def col_index_to_letter(col_idx: int) -> str:
    """Convert 1-based column index to Excel-style column label (1->A, 27->AA)."""
    out: list[str] = []
    n = max(1, col_idx)
    while n > 0:
        n, rem = divmod(n - 1, 26)
        out.append(chr(ord("A") + rem))
    out.reverse()
    return "".join(out)


@dataclass(frozen=True)
class GridCell:
    col: int  # 1-based
    coord: str  # e.g. "B4"
    value: str
    formula: str | None = None
    number_format: str = "General"
    cache_missing: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "col": self.col,
            "coord": self.coord,
            "value": self.value,
            "formula": self.formula,
            "number_format": self.number_format,
            "cache_missing": self.cache_missing,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> GridCell:
        return cls(
            col=int(data["col"]),
            coord=str(data.get("coord") or ""),
            value=str(data.get("value") or ""),
            formula=data.get("formula"),
            number_format=str(data.get("number_format") or "General"),
            cache_missing=bool(data.get("cache_missing", False)),
        )


@dataclass
class GridRow:
    row_index: int  # 1-based original row index
    cells: dict[int, GridCell] = field(default_factory=dict)  # col (1-based) -> GridCell

    def signature(self, max_col: int) -> str:
        return "\t".join(self.cells[c].value if c in self.cells else "" for c in range(1, max_col + 1))

    def to_dict(self) -> dict[str, Any]:
        return {
            "row_index": self.row_index,
            "cells": {str(c): cell.to_dict() for c, cell in sorted(self.cells.items())},
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> GridRow:
        raw_cells = data.get("cells") or {}
        cells = {int(k): GridCell.from_dict(v) for k, v in raw_cells.items()}
        return cls(row_index=int(data["row_index"]), cells=cells)


@dataclass
class TableSheetGrid:
    title: str
    sheet_index: int  # 1-based
    sheet_state: str = "visible"
    merged_ranges: list[str] = field(default_factory=list)
    max_row: int = 0
    max_col: int = 0
    rows: list[GridRow] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "title": self.title,
            "sheet_index": self.sheet_index,
            "sheet_state": self.sheet_state,
            "merged_ranges": self.merged_ranges,
            "max_row": self.max_row,
            "max_col": self.max_col,
            "rows": [r.to_dict() for r in self.rows],
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> TableSheetGrid:
        return cls(
            title=str(data.get("title") or f"Sheet{data.get('sheet_index', 1)}"),
            sheet_index=int(data.get("sheet_index") or 1),
            sheet_state=str(data.get("sheet_state") or "visible"),
            merged_ranges=list(data.get("merged_ranges") or []),
            max_row=int(data.get("max_row") or 0),
            max_col=int(data.get("max_col") or 0),
            rows=[GridRow.from_dict(r) for r in (data.get("rows") or [])],
        )


def build_grid_from_xlsx_sheet(sheet: Any) -> TableSheetGrid:
    """Build serializable TableSheetGrid from an XlsxSheetUnit."""
    rows_map: dict[int, dict[int, GridCell]] = {}
    max_row = 0
    max_col = 0
    for cell in sheet.cells:
        r = int(cell.row)
        c = int(cell.col)
        max_row = max(max_row, r)
        max_col = max(max_col, c)
        val = cell.cached_value if cell.cached_value is not None else (cell.raw_value or "")
        rows_map.setdefault(r, {})[c] = GridCell(
            col=c,
            coord=str(cell.coordinate),
            value=str(val),
            formula=cell.formula_text,
            number_format=str(cell.number_format or "General"),
            cache_missing=bool(cell.cache_missing),
        )
    rows = [GridRow(row_index=r, cells=rows_map[r]) for r in sorted(rows_map)]
    return TableSheetGrid(
        title=str(sheet.title),
        sheet_index=int(sheet.sheet_index),
        sheet_state=str(sheet.sheet_state),
        merged_ranges=list(sheet.merged_ranges),
        max_row=max_row,
        max_col=max_col,
        rows=rows,
    )


def build_grid_from_csv(title: str, csv_records: list[Any]) -> TableSheetGrid:
    """Build serializable TableSheetGrid from CsvRecordUnit list."""
    rows: list[GridRow] = []
    max_col = 0
    for rec in csv_records:
        r_idx = int(rec.record_index)
        cells: dict[int, GridCell] = {}
        for c_idx, raw_val in enumerate(rec.fields, start=1):
            val = str(raw_val)
            if val != "":
                cells[c_idx] = GridCell(
                    col=c_idx,
                    coord=f"{col_index_to_letter(c_idx)}{r_idx}",
                    value=val,
                )
            max_col = max(max_col, c_idx)
        if cells:
            rows.append(GridRow(row_index=r_idx, cells=cells))
    return TableSheetGrid(
        title=title,
        sheet_index=1,
        sheet_state="visible",
        merged_ranges=[],
        max_row=rows[-1].row_index if rows else 0,
        max_col=max_col,
        rows=rows,
    )


def _row_similarity(a: GridRow, b: GridRow, max_col: int) -> float:
    cols = set(a.cells.keys()) | set(b.cells.keys())
    if not cols:
        return 1.0
    exact = 0.0
    for c in cols:
        va = a.cells[c].value if c in a.cells else ""
        vb = b.cells[c].value if c in b.cells else ""
        if va == vb:
            exact += 1.0
        elif va and vb:
            exact += difflib.SequenceMatcher(None, va, vb, autojunk=False).ratio() * 0.65
    return exact / max(len(cols), 1)


def _detect_auto_key_col(rows_a: list[GridRow], rows_b: list[GridRow], max_col: int) -> int | None:
    """Detect a clean unique key column (skipping header row 1) when both sides share enough keys."""
    if len(rows_a) < 2 or len(rows_b) < 2 or max_col < 2:
        return None
    body_a = rows_a[1:]
    body_b = rows_b[1:]
    for col in range(1, min(max_col, 4) + 1):
        vals_a = [r.cells[col].value.strip() for r in body_a if col in r.cells and r.cells[col].value.strip()]
        vals_b = [r.cells[col].value.strip() for r in body_b if col in r.cells and r.cells[col].value.strip()]
        if len(vals_a) < 2 or len(vals_b) < 2:
            continue
        # Skip pure sequential row numbering (1, 2, 3...) because inserting a row shifts sequence numbers
        if all(v.isdigit() for v in vals_a) and all(v.isdigit() for v in vals_b):
            continue
        if len(set(vals_a)) != len(vals_a) or len(set(vals_b)) != len(vals_b):
            continue
        if len(vals_a) < len(body_a) * 0.8 or len(vals_b) < len(body_b) * 0.8:
            continue
        overlap = set(vals_a) & set(vals_b)
        if len(overlap) >= max(2, min(len(vals_a), len(vals_b)) // 2):
            return col
    return None


def _align_rows(
    rows_a: list[GridRow],
    rows_b: list[GridRow],
    max_col: int,
    *,
    key_col: int | None = None,
    align_mode: str = "auto",
) -> tuple[list[tuple[GridRow | None, GridRow | None]], int | None]:
    """Align rows by explicit/auto key column or monotone sequence alignment."""
    if not rows_a and not rows_b:
        return [], None
    if not rows_a:
        return [(None, rb) for rb in rows_b], None
    if not rows_b:
        return [(ra, None) for ra in rows_a], None

    if align_mode == "sequence":
        resolved_key = None
    elif key_col is not None:
        resolved_key = key_col
    else:
        resolved_key = _detect_auto_key_col(rows_a, rows_b, max_col)

    # Key-column alignment (keeps row 1 as header if both have row_index==1)
    if resolved_key is not None and resolved_key >= 1:
        aligned: list[tuple[GridRow | None, GridRow | None]] = []
        start_a, start_b = 0, 0
        if rows_a[0].row_index == 1 and rows_b[0].row_index == 1:
            aligned.append((rows_a[0], rows_b[0]))
            start_a, start_b = 1, 1

        b_by_key: dict[str, list[GridRow]] = {}
        b_no_key: list[GridRow] = []
        for rb in rows_b[start_b:]:
            kv = rb.cells[resolved_key].value.strip() if resolved_key in rb.cells else ""
            if kv:
                b_by_key.setdefault(kv, []).append(rb)
            else:
                b_no_key.append(rb)

        used_b_ids: set[int] = set()
        for ra in rows_a[start_a:]:
            kv = ra.cells[resolved_key].value.strip() if resolved_key in ra.cells else ""
            cand_list = b_by_key.get(kv) if kv else None
            if cand_list:
                rb = cand_list.pop(0)
                used_b_ids.add(id(rb))
                aligned.append((ra, rb))
            else:
                aligned.append((ra, None))

        for rb in rows_b[start_b:]:
            if id(rb) not in used_b_ids:
                aligned.append((None, rb))
        return aligned, resolved_key

    # SequenceMatcher + replace-hunk best pairing
    sigs_a = [r.signature(max_col) for r in rows_a]
    sigs_b = [r.signature(max_col) for r in rows_b]
    sm = difflib.SequenceMatcher(None, sigs_a, sigs_b, autojunk=False)
    aligned_seq: list[tuple[GridRow | None, GridRow | None]] = []
    for tag, i1, i2, j1, j2 in sm.get_opcodes():
        if tag == "equal":
            for ia, ib in zip(range(i1, i2), range(j1, j2), strict=True):
                aligned_seq.append((rows_a[ia], rows_b[ib]))
        elif tag == "delete":
            for ia in range(i1, i2):
                aligned_seq.append((rows_a[ia], None))
        elif tag == "insert":
            for ib in range(j1, j2):
                aligned_seq.append((None, rows_b[ib]))
        elif tag == "replace":
            sub_a = rows_a[i1:i2]
            sub_b = rows_b[j1:j2]
            if len(sub_a) == len(sub_b):
                for ra, rb in zip(sub_a, sub_b, strict=True):
                    aligned_seq.append((ra, rb))
            else:
                # Monotone DP inside hunk to pair modified rows vs inserted/deleted rows
                n, m = len(sub_a), len(sub_b)
                dp = [[0.0] * (m + 1) for _ in range(n + 1)]
                bt = [[0] * (m + 1) for _ in range(n + 1)]
                for r in range(1, n + 1):
                    for c in range(1, m + 1):
                        best = dp[r - 1][c]
                        choice = 2
                        if dp[r][c - 1] > best:
                            best = dp[r][c - 1]
                            choice = 3
                        sim = _row_similarity(sub_a[r - 1], sub_b[c - 1], max_col)
                        if sim >= 0.35 and dp[r - 1][c - 1] + sim > best:
                            best = dp[r - 1][c - 1] + sim
                            choice = 1
                        dp[r][c] = best
                        bt[r][c] = choice
                hunk_pairs: list[tuple[GridRow | None, GridRow | None]] = []
                r, c = n, m
                while r > 0 or c > 0:
                    if r > 0 and c > 0 and bt[r][c] == 1:
                        hunk_pairs.append((sub_a[r - 1], sub_b[c - 1]))
                        r -= 1
                        c -= 1
                    elif r > 0 and (c == 0 or bt[r][c] == 2):
                        hunk_pairs.append((sub_a[r - 1], None))
                        r -= 1
                    else:
                        hunk_pairs.append((None, sub_b[c - 1]))
                        c -= 1
                hunk_pairs.reverse()
                aligned_seq.extend(hunk_pairs)

    return aligned_seq, None


def _match_sheets(
    sheets_a: list[TableSheetGrid], sheets_b: list[TableSheetGrid]
) -> list[tuple[TableSheetGrid | None, TableSheetGrid | None]]:
    """Pair sheets by exact title, case-folded title, or single-sheet cross-format fallback."""
    if len(sheets_a) == 1 and len(sheets_b) == 1:
        return [(sheets_a[0], sheets_b[0])]

    b_by_exact: dict[str, list[TableSheetGrid]] = {}
    b_by_lower: dict[str, list[TableSheetGrid]] = {}
    for sb in sheets_b:
        b_by_exact.setdefault(sb.title, []).append(sb)
        b_by_lower.setdefault(sb.title.casefold(), []).append(sb)

    used_b: set[int] = set()
    matched: list[tuple[TableSheetGrid | None, TableSheetGrid | None]] = []
    rem_a: list[TableSheetGrid] = []

    for sa in sheets_a:
        cand = [s for s in b_by_exact.get(sa.title, []) if id(s) not in used_b]
        if cand:
            sb = cand[0]
            used_b.add(id(sb))
            matched.append((sa, sb))
        else:
            rem_a.append(sa)

    still_rem_a: list[TableSheetGrid] = []
    for sa in rem_a:
        cand = [s for s in b_by_lower.get(sa.title.casefold(), []) if id(s) not in used_b]
        if cand:
            sb = cand[0]
            used_b.add(id(sb))
            matched.append((sa, sb))
        else:
            still_rem_a.append(sa)

    for sa in still_rem_a:
        matched.append((sa, None))
    for sb in sheets_b:
        if id(sb) not in used_b:
            matched.append((None, sb))
    return matched


def compare_table_sheets(
    sheets_a: list[TableSheetGrid],
    sheets_b: list[TableSheetGrid],
    *,
    input_a_id: str,
    input_b_id: str,
    prefix: str,
    key_col: int | None = None,
    align_mode: str = "auto",
) -> tuple[list[dict[str, Any]], dict[str, Any], list[dict[str, Any]]]:
    """Compare two lists of TableSheetGrid at cell + formula granularity.

    Returns:
        (evidence_records, table_summary_metrics, ui_sheets_payload)
    """
    sheet_pairs = _match_sheets(sheets_a, sheets_b)
    evidence: list[dict[str, Any]] = []
    ui_sheets: list[dict[str, Any]] = []

    summary: dict[str, Any] = {
        "sheets_compared": 0,
        "sheets_only_a": [],
        "sheets_only_b": [],
        "changed_cells": 0,
        "formula_only_changes": 0,
        "added_rows": 0,
        "deleted_rows": 0,
        "total_table_events": 0,
    }

    ev_seq = 0

    def next_ev() -> tuple[str, str]:
        nonlocal ev_seq
        ev_seq += 1
        return f"{prefix}_tbl_{ev_seq:04d}", f"tbl_{ev_seq:04d}"

    for sp_idx, (sa, sb) in enumerate(sheet_pairs, start=1):
        title_a = sa.title if sa else None
        title_b = sb.title if sb else None
        display_title = title_a or title_b or f"Sheet{sp_idx}"
        max_col = max(sa.max_col if sa else 0, sb.max_col if sb else 0)
        col_letters = [col_index_to_letter(c) for c in range(1, max_col + 1)]

        # Extract column header labels from row 1 if available
        header_row = (sa.rows[0] if sa and sa.rows else None) or (sb.rows[0] if sb and sb.rows else None)
        col_headers = [
            header_row.cells[c].value if (header_row and c in header_row.cells) else col_index_to_letter(c)
            for c in range(1, max_col + 1)
        ]

        if sa is None and sb is not None:
            summary["sheets_only_b"].append(sb.title)
            eid, evtid = next_ev()
            evidence.append(
                {
                    "evidence_id": eid,
                    "event_id": evtid,
                    "parent_evidence_id": None,
                    "channel": "table",
                    "evidence_type": "DIFF_ADD",
                    "field_name": sb.title,
                    "old_text": None,
                    "new_text": f"工作表「{sb.title}」（共 {len(sb.rows)} 行）",
                    "explanation": f"新增工作表「{sb.title}」，包含 {len(sb.rows)} 行有效数据。",
                    "anchors": [
                        {
                            "side": "B",
                            "input_id": input_b_id,
                            "unit_index": sb.sheet_index,
                            "granularity": "cell",
                            "logical_path": f"table/{sb.title}",
                        }
                    ],
                    "source_info": {"sheet_b": sb.title, "diff_kind": "sheet_added"},
                }
            )
            ui_rows = [
                {
                    "row_status": "add",
                    "row_a": None,
                    "row_b": rb.row_index,
                    "cells": [
                        {
                            "col": c,
                            "col_letter": col_index_to_letter(c),
                            "status": "add" if c in rb.cells else "equal",
                            "a": None,
                            "b": rb.cells[c].to_dict() if c in rb.cells else None,
                            "evidence_id": eid if c in rb.cells else None,
                        }
                        for c in range(1, max_col + 1)
                    ],
                }
                for rb in sb.rows
            ]
            ui_sheets.append(
                {
                    "sheet_key": f"sheet_{sp_idx}",
                    "title": display_title,
                    "title_a": None,
                    "title_b": sb.title,
                    "status": "only_b",
                    "sheet_index_a": None,
                    "sheet_index_b": sb.sheet_index,
                    "sheet_state_a": None,
                    "sheet_state_b": sb.sheet_state,
                    "key_col": None,
                    "max_col": max_col,
                    "col_letters": col_letters,
                    "col_headers": col_headers,
                    "stats": {
                        "changed_cells": 0,
                        "formula_only_changes": 0,
                        "added_rows": len(sb.rows),
                        "deleted_rows": 0,
                    },
                    "rows": ui_rows,
                }
            )
            summary["added_rows"] += len(sb.rows)
            continue

        if sb is None and sa is not None:
            summary["sheets_only_a"].append(sa.title)
            eid, evtid = next_ev()
            evidence.append(
                {
                    "evidence_id": eid,
                    "event_id": evtid,
                    "parent_evidence_id": None,
                    "channel": "table",
                    "evidence_type": "DIFF_DEL",
                    "field_name": sa.title,
                    "old_text": f"工作表「{sa.title}」（共 {len(sa.rows)} 行）",
                    "new_text": None,
                    "explanation": f"删除工作表「{sa.title}」，原包含 {len(sa.rows)} 行有效数据。",
                    "anchors": [
                        {
                            "side": "A",
                            "input_id": input_a_id,
                            "unit_index": sa.sheet_index,
                            "granularity": "cell",
                            "logical_path": f"table/{sa.title}",
                        }
                    ],
                    "source_info": {"sheet_a": sa.title, "diff_kind": "sheet_deleted"},
                }
            )
            ui_rows = [
                {
                    "row_status": "del",
                    "row_a": ra.row_index,
                    "row_b": None,
                    "cells": [
                        {
                            "col": c,
                            "col_letter": col_index_to_letter(c),
                            "status": "del" if c in ra.cells else "equal",
                            "a": ra.cells[c].to_dict() if c in ra.cells else None,
                            "b": None,
                            "evidence_id": eid if c in ra.cells else None,
                        }
                        for c in range(1, max_col + 1)
                    ],
                }
                for ra in sa.rows
            ]
            ui_sheets.append(
                {
                    "sheet_key": f"sheet_{sp_idx}",
                    "title": display_title,
                    "title_a": sa.title,
                    "title_b": None,
                    "status": "only_a",
                    "sheet_index_a": sa.sheet_index,
                    "sheet_index_b": None,
                    "sheet_state_a": sa.sheet_state,
                    "sheet_state_b": None,
                    "key_col": None,
                    "max_col": max_col,
                    "col_letters": col_letters,
                    "col_headers": col_headers,
                    "stats": {
                        "changed_cells": 0,
                        "formula_only_changes": 0,
                        "added_rows": 0,
                        "deleted_rows": len(sa.rows),
                    },
                    "rows": ui_rows,
                }
            )
            summary["deleted_rows"] += len(sa.rows)
            continue

        assert sa is not None and sb is not None
        summary["sheets_compared"] += 1
        aligned_rows, used_key_col = _align_rows(
            sa.rows, sb.rows, max_col, key_col=key_col, align_mode=align_mode
        )

        sheet_changed_cells = 0
        sheet_formula_only = 0
        sheet_added_rows = 0
        sheet_deleted_rows = 0
        ui_rows_out: list[dict[str, Any]] = []

        for ra, rb in aligned_rows:
            if ra is None and rb is not None:
                sheet_added_rows += 1
                summary["added_rows"] += 1
                eid, evtid = next_ev()
                row_preview = " | ".join(
                    f"{rb.cells[c].coord}:{rb.cells[c].value}" for c in sorted(rb.cells)
                )
                evidence.append(
                    {
                        "evidence_id": eid,
                        "event_id": evtid,
                        "parent_evidence_id": None,
                        "channel": "table",
                        "evidence_type": "DIFF_ADD",
                        "field_name": f"{sb.title}!R{rb.row_index}",
                        "old_text": None,
                        "new_text": row_preview,
                        "explanation": f"工作表「{sb.title}」第 {rb.row_index} 行为新增行。",
                        "anchors": [
                            {
                                "side": "B",
                                "input_id": input_b_id,
                                "unit_index": sb.sheet_index,
                                "granularity": "cell",
                                "logical_path": f"table/{sb.title}/row/{rb.row_index}",
                            }
                        ],
                        "source_info": {
                            "sheet_b": sb.title,
                            "row_b": rb.row_index,
                            "diff_kind": "row_added",
                        },
                    }
                )
                ui_rows_out.append(
                    {
                        "row_status": "add",
                        "row_a": None,
                        "row_b": rb.row_index,
                        "cells": [
                            {
                                "col": c,
                                "col_letter": col_index_to_letter(c),
                                "status": "add" if c in rb.cells else "equal",
                                "a": None,
                                "b": rb.cells[c].to_dict() if c in rb.cells else None,
                                "evidence_id": eid if c in rb.cells else None,
                            }
                            for c in range(1, max_col + 1)
                        ],
                    }
                )
                continue

            if rb is None and ra is not None:
                sheet_deleted_rows += 1
                summary["deleted_rows"] += 1
                eid, evtid = next_ev()
                row_preview = " | ".join(
                    f"{ra.cells[c].coord}:{ra.cells[c].value}" for c in sorted(ra.cells)
                )
                evidence.append(
                    {
                        "evidence_id": eid,
                        "event_id": evtid,
                        "parent_evidence_id": None,
                        "channel": "table",
                        "evidence_type": "DIFF_DEL",
                        "field_name": f"{sa.title}!R{ra.row_index}",
                        "old_text": row_preview,
                        "new_text": None,
                        "explanation": f"工作表「{sa.title}」第 {ra.row_index} 行已删除。",
                        "anchors": [
                            {
                                "side": "A",
                                "input_id": input_a_id,
                                "unit_index": sa.sheet_index,
                                "granularity": "cell",
                                "logical_path": f"table/{sa.title}/row/{ra.row_index}",
                            }
                        ],
                        "source_info": {
                            "sheet_a": sa.title,
                            "row_a": ra.row_index,
                            "diff_kind": "row_deleted",
                        },
                    }
                )
                ui_rows_out.append(
                    {
                        "row_status": "del",
                        "row_a": ra.row_index,
                        "row_b": None,
                        "cells": [
                            {
                                "col": c,
                                "col_letter": col_index_to_letter(c),
                                "status": "del" if c in ra.cells else "equal",
                                "a": ra.cells[c].to_dict() if c in ra.cells else None,
                                "b": None,
                                "evidence_id": eid if c in ra.cells else None,
                            }
                            for c in range(1, max_col + 1)
                        ],
                    }
                )
                continue

            assert ra is not None and rb is not None
            row_has_diff = False
            row_cells_ui: list[dict[str, Any]] = []

            for c in range(1, max_col + 1):
                ca = ra.cells.get(c)
                cb = rb.cells.get(c)
                va = ca.value if ca else ""
                vb = cb.value if cb else ""
                fa = ca.formula if ca else None
                fb = cb.formula if cb else None

                val_diff = va != vb
                formula_diff = fa != fb

                if not val_diff and not formula_diff:
                    row_cells_ui.append(
                        {
                            "col": c,
                            "col_letter": col_index_to_letter(c),
                            "status": "equal",
                            "a": ca.to_dict() if ca else None,
                            "b": cb.to_dict() if cb else None,
                            "evidence_id": None,
                        }
                    )
                    continue

                row_has_diff = True
                sheet_changed_cells += 1
                summary["changed_cells"] += 1
                coord_a = ca.coord if ca else f"{col_index_to_letter(c)}{ra.row_index}"
                coord_b = cb.coord if cb else f"{col_index_to_letter(c)}{rb.row_index}"
                coord_label = coord_a if coord_a == coord_b else f"{coord_a} ↔ {coord_b}"

                if not val_diff and formula_diff:
                    cell_status = "formula_changed"
                    sheet_formula_only += 1
                    summary["formula_only_changes"] += 1
                    ev_type = "DIFF_MOD"
                    old_disp = f"{va}（公式：{fa}）" if fa else f"{va}（硬编码数值）"
                    new_disp = f"{vb}（公式：{fb}）" if fb else f"{vb}（硬编码数值）"
                    expl = f"单元格 {sa.title}!{coord_label} 显示值一致，但公式结构发生变化。"
                elif ca is None:
                    cell_status = "add"
                    ev_type = "DIFF_ADD"
                    old_disp = None
                    new_disp = f"{vb}（公式：{fb}）" if fb else vb
                    expl = f"单元格 {sb.title}!{coord_b} 新增内容。"
                elif cb is None:
                    cell_status = "del"
                    ev_type = "DIFF_DEL"
                    old_disp = f"{va}（公式：{fa}）" if fa else va
                    new_disp = None
                    expl = f"单元格 {sa.title}!{coord_a} 内容已删除。"
                else:
                    cell_status = "mod"
                    ev_type = "DIFF_MOD"
                    old_disp = f"{va}（公式：{fa}）" if fa else va
                    new_disp = f"{vb}（公式：{fb}）" if fb else vb
                    tail = "（同时涉及公式变更）" if formula_diff else ""
                    expl = f"单元格 {sa.title}!{coord_label} 数值发生变化{tail}。"

                eid, evtid = next_ev()
                evidence.append(
                    {
                        "evidence_id": eid,
                        "event_id": evtid,
                        "parent_evidence_id": None,
                        "channel": "table",
                        "evidence_type": ev_type,
                        "field_name": f"{sa.title}!{coord_label}",
                        "old_text": old_disp,
                        "new_text": new_disp,
                        "explanation": expl,
                        "anchors": [
                            {
                                "side": "A",
                                "input_id": input_a_id,
                                "unit_index": sa.sheet_index,
                                "granularity": "cell",
                                "logical_path": f"table/{sa.title}/{coord_a}",
                            },
                            {
                                "side": "B",
                                "input_id": input_b_id,
                                "unit_index": sb.sheet_index,
                                "granularity": "cell",
                                "logical_path": f"table/{sb.title}/{coord_b}",
                            },
                        ],
                        "source_info": {
                            "sheet_a": sa.title,
                            "sheet_b": sb.title,
                            "row_a": ra.row_index,
                            "row_b": rb.row_index,
                            "col": c,
                            "coord_a": coord_a,
                            "coord_b": coord_b,
                            "value_a": va,
                            "value_b": vb,
                            "formula_a": fa,
                            "formula_b": fb,
                            "diff_kind": cell_status,
                        },
                    }
                )
                row_cells_ui.append(
                    {
                        "col": c,
                        "col_letter": col_index_to_letter(c),
                        "status": cell_status,
                        "a": ca.to_dict() if ca else None,
                        "b": cb.to_dict() if cb else None,
                        "evidence_id": eid,
                    }
                )

            ui_rows_out.append(
                {
                    "row_status": "mod" if row_has_diff else "equal",
                    "row_a": ra.row_index,
                    "row_b": rb.row_index,
                    "cells": row_cells_ui,
                }
            )

        has_changes = bool(sheet_changed_cells or sheet_added_rows or sheet_deleted_rows)
        ui_sheets.append(
            {
                "sheet_key": f"sheet_{sp_idx}",
                "title": display_title,
                "title_a": sa.title,
                "title_b": sb.title,
                "status": "changed" if has_changes else "equal",
                "sheet_index_a": sa.sheet_index,
                "sheet_index_b": sb.sheet_index,
                "sheet_state_a": sa.sheet_state,
                "sheet_state_b": sb.sheet_state,
                "key_col": used_key_col,
                "max_col": max_col,
                "col_letters": col_letters,
                "col_headers": col_headers,
                "stats": {
                    "changed_cells": sheet_changed_cells,
                    "formula_only_changes": sheet_formula_only,
                    "added_rows": sheet_added_rows,
                    "deleted_rows": sheet_deleted_rows,
                },
                "rows": ui_rows_out,
            }
        )

    summary["total_table_events"] = len(evidence)
    return evidence, summary, ui_sheets
