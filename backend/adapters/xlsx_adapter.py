"""XLSX adapter using openpyxl: dual-channel formula text vs cached values, merged cells, and missing-cache gaps (§3.1 & A10)."""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from openpyxl import load_workbook

XLSX_ADAPTER_VERSION = "xlsx_adapter_v2.0"


@dataclass
class XlsxCellRecord:
    sheet_name: str
    coordinate: str  # e.g. "B3"
    row: int  # 1-based
    col: int  # 1-based
    formula_text: str | None  # raw formula starting with "=" when present
    cached_value: str | None  # "UNKNOWN" when formula exists but cached value is missing (§3.1 [16])
    raw_value: str | None  # non-formula literal value
    number_format: str
    cache_missing: bool = False


@dataclass
class XlsxSheetUnit:
    sheet_index: int  # 1-based
    title: str
    sheet_state: str  # "visible" | "hidden" | "veryHidden"
    merged_ranges: list[str]
    cells: list[XlsxCellRecord]
    formula_text_lines: list[str]
    value_text_lines: list[str]
    gaps: list[dict[str, Any]] = field(default_factory=list)


@dataclass
class XlsxDocumentResult:
    sheets: list[XlsxSheetUnit]
    gaps: list[dict[str, Any]] = field(default_factory=list)

    @property
    def combined_text(self) -> str:
        """Render deterministic sheet/cell lines preserving both value and formula channels."""
        parts: list[str] = []
        for s in self.sheets:
            tag = f"[Sheet:{s.title}|state={s.sheet_state}]"
            parts.append(tag)
            parts.extend(s.value_text_lines)
        return "\n".join(parts)


def extract_xlsx_workbook(
    path: Path | str, *, include_hidden_sheets: bool = True
) -> XlsxDocumentResult:
    """Parse an XLSX workbook without executing macros or external formulas (§3.1 & [16]).

    - Loads twice: data_only=False (formula channel) and data_only=True (cached value channel).
    - If a cell contains a formula (`=...`) and cached value is None, marks cached_value='UNKNOWN'
      and emits a FORMULA_CACHE_MISSING gap (NEVER treats missing cache as empty/zero).
    """
    file_path = Path(path)
    # 原件按摘要存储，没有扩展名。两个视图分别从独立的二进制流读取。
    with file_path.open("rb") as formulas, file_path.open("rb") as values:
        wb_formulas = load_workbook(formulas, data_only=False, read_only=False)
        try:
            wb_values = load_workbook(values, data_only=True, read_only=False)
        except Exception:
            wb_formulas.close()
            raise

    sheets_out: list[XlsxSheetUnit] = []
    all_gaps: list[dict[str, Any]] = []

    try:
        for s_idx, sheet_name in enumerate(wb_formulas.sheetnames, start=1):
            ws_f = wb_formulas[sheet_name]
            ws_v = wb_values[sheet_name]
            state = str(getattr(ws_f, "sheet_state", "visible") or "visible")
            if state != "visible" and not include_hidden_sheets:
                continue

            merged = sorted(str(rng) for rng in ws_f.merged_cells.ranges)
            cells: list[XlsxCellRecord] = []
            formula_lines: list[str] = []
            value_lines: list[str] = []
            sheet_gaps: list[dict[str, Any]] = []

            if state != "visible":
                sheet_gaps.append(
                    {
                        "sheet": sheet_name,
                        "sheet_index": s_idx,
                        "reason": f"HIDDEN_SHEET_INCLUDED({state})",
                    }
                )

            max_row = ws_f.max_row or 0
            max_col = ws_f.max_column or 0
            for r in range(1, max_row + 1):
                row_val_tokens: list[str] = []
                row_form_tokens: list[str] = []
                has_row_data = False
                for c in range(1, max_col + 1):
                    cf = ws_f.cell(row=r, column=c)
                    cv = ws_v.cell(row=r, column=c)
                    f_val = cf.value
                    v_val = cv.value
                    if f_val is None and v_val is None:
                        continue
                    has_row_data = True
                    coord = cf.coordinate
                    num_fmt = str(cf.number_format or "General")

                    is_formula = isinstance(f_val, str) and f_val.startswith("=")
                    if is_formula:
                        cache_missing = v_val is None
                        cached_str = "UNKNOWN" if cache_missing else str(v_val)
                        rec = XlsxCellRecord(
                            sheet_name=sheet_name,
                            coordinate=coord,
                            row=r,
                            col=c,
                            formula_text=f_val,
                            cached_value=cached_str,
                            raw_value=None,
                            number_format=num_fmt,
                            cache_missing=cache_missing,
                        )
                        cells.append(rec)
                        row_form_tokens.append(f"{coord}={f_val}")
                        row_val_tokens.append(f"{coord}:{cached_str}[formula:{f_val}]")
                        if cache_missing:
                            sheet_gaps.append(
                                {
                                    "sheet": sheet_name,
                                    "sheet_index": s_idx,
                                    "cell": coord,
                                    "formula": f_val,
                                    "reason": "FORMULA_CACHE_MISSING",
                                }
                            )
                    else:
                        val_str = str(f_val)
                        rec = XlsxCellRecord(
                            sheet_name=sheet_name,
                            coordinate=coord,
                            row=r,
                            col=c,
                            formula_text=None,
                            cached_value=val_str,
                            raw_value=val_str,
                            number_format=num_fmt,
                            cache_missing=False,
                        )
                        cells.append(rec)
                        row_val_tokens.append(f"{coord}:{val_str}")
                        row_form_tokens.append(f"{coord}:{val_str}")

                if has_row_data:
                    value_lines.append(f"{sheet_name}!R{r}: " + " | ".join(row_val_tokens))
                    formula_lines.append(f"{sheet_name}!R{r}: " + " | ".join(row_form_tokens))

            sheets_out.append(
                XlsxSheetUnit(
                    sheet_index=s_idx,
                    title=sheet_name,
                    sheet_state=state,
                    merged_ranges=merged,
                    cells=cells,
                    formula_text_lines=formula_lines,
                    value_text_lines=value_lines,
                    gaps=sheet_gaps,
                )
            )
            all_gaps.extend(sheet_gaps)
    finally:
        wb_formulas.close()
        wb_values.close()

    return XlsxDocumentResult(sheets=sheets_out, gaps=all_gaps)
