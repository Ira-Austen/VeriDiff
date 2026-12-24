"""对已由解析器定位的原页表格做字段核对。这里不推断表格或续接关系。"""

from __future__ import annotations

import difflib
import re
from collections.abc import Iterator
from dataclasses import dataclass, field, replace
from itertools import pairwise
from typing import TYPE_CHECKING

from backend.pipeline.fields import (
    CriticalField,
    FieldDiff,
    compare_critical_fields,
    extract_critical_fields,
)

if TYPE_CHECKING:
    from backend.pipeline.diff import StitchedDocument


@dataclass(frozen=True)
class TableCell:
    start: int
    end: int
    row: int
    column: int
    rowspan: int
    colspan: int
    logical_row: int | None = None
    logical_column: int | None = None
    logical_colspan: int | None = None

    @property
    def address(self) -> str:
        path = f"/cell/{self.row}/{self.column}/{self.rowspan}/{self.colspan}"
        if self.logical_row is not None:
            path += f"/logical/{self.logical_row}/{self.logical_column}/{self.logical_colspan}"
        return path


def physical_cells(block: dict) -> tuple[TableCell, ...]:
    """折算原始 HTML 文字首尾空格与空列。不能将前导制表符算入正文偏移。"""
    raw = block["text"]
    offset = len(raw) - len(raw.lstrip())
    length = len(raw.strip())
    return tuple(
        TableCell(
            **{
                **cell,
                "start": min(length, max(0, cell["start"] - offset)),
                "end": min(length, max(0, cell["end"] - offset)),
            }
        )
        for cell in block.get("table_cells", ())
    )


_Paragraph = tuple[str, int, int, int]
_TablePart = tuple[_Paragraph, tuple[TableCell, ...]]
_TableKey = tuple[tuple[str, ...], tuple[tuple[int, int, int, int], ...]]
_RowEdits = tuple[set[int], set[int]]


@dataclass
class ComparisonBlocks:
    paragraphs: list[_Paragraph]
    tables: dict[int, tuple[TableCell, ...]]
    keys: list[str | tuple[int, int]]
    one_sided: list[_Paragraph] = field(default_factory=list)


@dataclass
class _Replacement:
    token: int
    stop: int
    parts: list[_TablePart]
    one_sided: set[int]


@dataclass
class _WholeTable:
    indices: list[int]
    cells: list[TableCell]
    # 每个原页片段首格在整表中的序号及对应物理页。
    pages: dict[int, int]


_TableIndex = dict[_TableKey, _WholeTable | None]


def _whole_table(doc: StitchedDocument, indices: list[int]) -> _WholeTable | None:
    if indices[-1] - indices[0] + 1 != len(indices):
        return None  # 续表之间夹有正文，不能挪动原文位置。
    cells = []
    pages = {}
    rows = 0
    first_page_cells: tuple[TableCell, ...] = ()
    first_page_start = 0
    for part_idx, index in enumerate(indices):
        _, start, _, page = doc.paragraphs[index]
        part = doc.tables.get(start)
        if not part:
            return None
        if part_idx == 0:
            first_page_cells = part
            first_page_start = start
            body_cells = part
            skip = 0
        else:
            # 允许跳过已由 DocVortex 核实的续页重复表头（前导无 logical_row 且与首页前 skip 行逐格一致）。
            skipped = [c for c in part if c.logical_row is None]
            body_cells = tuple(c for c in part if c.logical_row is not None)
            if not body_cells:
                return None
            if skipped:
                skip = max(c.row + c.rowspan - 1 for c in skipped)
                if any(c.row <= skip for c in body_cells):
                    return None
                expected_head = [
                    (c.row, c.column, c.rowspan, c.colspan, doc.body_text[first_page_start + c.start : first_page_start + c.end])
                    for c in first_page_cells
                    if c.row <= skip
                ]
                actual_head = [
                    (c.row, c.column, c.rowspan, c.colspan, doc.body_text[start + c.start : start + c.end])
                    for c in skipped
                ]
                if not expected_head or actual_head != expected_head:
                    return None
            else:
                skip = 0
        pages[len(cells)] = page
        for cell in body_cells:
            expected_logical_row = rows + cell.row - skip
            if len(indices) > 1 and (
                cell.logical_row != expected_logical_row
                or not cell.logical_column
                or not cell.logical_colspan
            ):
                return None
            if len(indices) == 1 and cell.logical_row is not None:
                return None
            cells.append(
                TableCell(
                    start + cell.start,
                    start + cell.end,
                    expected_logical_row,
                    cell.logical_column or cell.column,
                    cell.rowspan,
                    cell.logical_colspan or cell.colspan,
                )
            )
        rows += max(c.row + c.rowspan - 1 for c in body_cells) - skip
    return _WholeTable(indices, cells, pages)


def _table_index(doc: StitchedDocument) -> tuple[_TableIndex, _TableIndex, _TableIndex]:
    by_header: _TableIndex = {}
    by_labels: _TableIndex = {}
    by_title: _TableIndex = {}
    for indices in doc.table_groups:
        table = _whole_table(doc, indices)
        if not table:
            continue
        first_row = tuple(doc.body_text[c.start : c.end] for c in table.cells if c.row == 1)
        grid = tuple((c.row, c.column, c.rowspan, c.colspan) for c in table.cells)
        if any(value.strip() for value in first_row):
            key = (first_row, grid)
            by_header[key] = None if key in by_header else table
            # 增删行会改变网格。此时要求表头在所有行数的表中都唯一。
            title = (first_row, ())
            by_title[title] = None if title in by_title else table
        # 首行也可能直接列出评分。只用完全相同且不重复的文字行名补配，排除纯序号。
        column = tuple(doc.body_text[c.start : c.end] for c in table.cells if c.column == 1)
        labels = [value for value in column[1:] if any(ch.isalpha() for ch in value)]
        if len(labels) >= 2 and len(labels) == len(set(labels)):
            key = (column, grid)
            by_labels[key] = None if key in by_labels else table
    return by_header, by_labels, by_title


def _table_pairs(
    left: StitchedDocument, right: StitchedDocument
) -> Iterator[tuple[_WholeTable, _WholeTable, _RowEdits | None]]:
    if not left.table_groups or not right.table_groups:
        return
    headers_a, labels_a, titles_a = _table_index(left)
    headers_b, labels_b, titles_b = _table_index(right)
    used_left, used_right = set(), set()
    # 两张表可能共用行名。先核实相同表头，再按首列补配首行发生变化的表。
    for source, target in ((headers_a, headers_b), (titles_a, titles_b), (labels_a, labels_b)):
        for (values, grid), x in source.items():
            y = target.get((values, grid))
            if not x or not y or x.indices[0] in used_left or y.indices[0] in used_right:
                continue
            # 同名表的增删关系即使无法核实，也不能凭相同行名将其另配给其他表。
            used_left.add(x.indices[0])
            used_right.add(y.indices[0])
            edits = None
            title = (values, ())
            if titles_a.get(title) is x and titles_b.get(title) is y:
                edits = _row_edits(left, right, x, y)
            if edits or (grid and (len(x.pages) > 1 or len(y.pages) > 1)):
                yield x, y, edits


def _row_labels(doc: StitchedDocument, table: _WholeTable) -> tuple[int, list[str]] | None:
    """只接受没有合并格的矩形表，允许文字行名前有一列纯序号。"""
    width = sum(c.row == 1 for c in table.cells)
    if width < 2 or len(table.cells) % width:
        return None
    for i, cell in enumerate(table.cells):
        if (
            cell.rowspan != 1 or cell.colspan != 1
            or cell.row != i // width + 1 or cell.column != i % width + 1
        ):
            return None

    def column(index: int) -> list[str]:
        return [doc.body_text[c.start : c.end] for c in table.cells[width + index :: width]]

    labels = column(0)
    offset = 0
    if width >= 3 and all(v.isdecimal() for v in labels):
        offset = 1
        labels = column(1)
    if len(labels) < 2 or len(set(labels)) != len(labels):
        return None
    if not all(any(c.isalpha() for c in v) for v in labels):
        return None
    return offset, labels


def _row_edits(
    left: StitchedDocument, right: StitchedDocument, x: _WholeTable, y: _WholeTable
) -> _RowEdits | None:
    a, b = _row_labels(left, x), _row_labels(right, y)
    if not a or not b or a[0] != b[0] or a[1] == b[1]:
        return None
    old, new = a[1], b[1]
    common = set(old).intersection(new)
    if len(common) < 2:
        return None
    # 金额、日期等也可能含文字，不能拿变化的字段本身充当行名。
    if any(
        item.field_type in {"amount", "percentage", "score", "date"}
        for label in set(old).union(new)
        for item in extract_critical_fields(label)
    ):
        return None
    # 两个相邻共同项之间若双方都有新名称，无法区分改名与增删。
    positions = {v: i for i, v in enumerate(new, 1)}
    matches = [(0, 0)]
    matches.extend((i, positions[v]) for i, v in enumerate(old, 1) if v in common)
    matches.append((len(old) + 1, len(new) + 1))
    for (i, j), (next_i, next_j) in pairwise(matches):
        if next_j <= j or (next_i > i + 1 and next_j > j + 1):
            return None
    return (
        {i for i, v in enumerate(old, 1) if v not in common},
        {i for i, v in enumerate(new, 1) if v not in common},
    )


def _row_cuts(table: _WholeTable) -> list[int]:
    return [i for i, c in enumerate(table.cells) if c.column == 1] + [len(table.cells)]


def _split_table(
    doc: StitchedDocument, table: _WholeTable, cuts: list[int], *, by_row: bool = False
) -> list[_TablePart]:
    parts = []
    page = table.pages[0]
    for i, j in pairwise(cuts):
        page = table.pages.get(i, page)
        cells = table.cells[i:j]
        # 忽略片段两端空单元格之间的分隔符，保留空列坐标及格内原文。
        occupied = [c for c in cells if c.start < c.end]
        if not occupied:
            return []
        start, end = occupied[0].start, occupied[-1].end
        local = tuple(
            replace(
                c,
                start=max(0, min(end, c.start) - start),
                end=max(0, min(end, c.end) - start),
                row=1 if by_row else c.row,
            )
            for c in cells
        )
        parts.append(((doc.body_text[start:end], start, end, page), local))
    return parts


def _comparison_blocks(
    doc: StitchedDocument, replacements: dict[int, _Replacement]
) -> ComparisonBlocks:
    if not replacements:
        return ComparisonBlocks(doc.paragraphs, doc.tables, [p[0] for p in doc.paragraphs])
    paragraphs, keys, one_sided = [], [], []
    tables = doc.tables.copy()
    index = 0
    while index < len(doc.paragraphs):
        if index not in replacements:
            paragraph = doc.paragraphs[index]
            paragraphs.append(paragraph)
            keys.append(paragraph[0])
            index += 1
            continue
        replacement = replacements[index]
        index = replacement.stop
        paired = 0
        for number, (paragraph, cells) in enumerate(replacement.parts):
            tables[paragraph[1]] = cells
            if number in replacement.one_sided:
                one_sided.append(paragraph)
                continue
            paragraphs.append(paragraph)
            keys.append((replacement.token, paired))
            paired += 1
    return ComparisonBlocks(paragraphs, tables, keys, one_sided)


def align_table_breaks(
    left: StitchedDocument, right: StitchedDocument
) -> tuple[ComparisonBlocks, ComparisonBlocks]:
    """对齐已核实的表格行与分页位置。原始区块仍用于定位。"""
    a, b = {}, {}
    for x, y, edits in _table_pairs(left, right):
        if edits:
            old = _split_table(left, x, _row_cuts(x), by_row=True)
            new = _split_table(right, y, _row_cuts(y), by_row=True)
        else:
            cuts = sorted(x.pages.keys() | y.pages.keys() | {len(x.cells)})
            old, new = _split_table(left, x, cuts), _split_table(right, y, cuts)
        if old and new:
            token = x.indices[0]
            removed, added = edits or (set(), set())
            a[token] = _Replacement(token, x.indices[-1] + 1, old, removed)
            b[y.indices[0]] = _Replacement(token, y.indices[-1] + 1, new, added)
    return _comparison_blocks(left, a), _comparison_blocks(right, b)


def _ranges(text: str, cells: tuple[TableCell, ...] | None) -> Iterator[tuple[int, int]]:
    if cells is None:
        yield 0, len(text)
    elif cells:
        for cell in cells:
            if cell.start < cell.end:
                yield cell.start, cell.end
    else:
        # 无网格的 OCR 结果也会用普通空格分列。保留原文，禁止跨空白拼数。
        for match in re.finditer(r"\S+", text):
            yield match.span()


def _shift(item: CriticalField, offset: int) -> CriticalField:
    return replace(item, char_start=offset + item.char_start, char_end=offset + item.char_end)


def fields_in_block(
    text: str, start: int, cells: tuple[TableCell, ...] | None
) -> Iterator[CriticalField]:
    for lo, hi in _ranges(text, cells):
        for item in extract_critical_fields(text[lo:hi]):
            yield _shift(item, start + lo)


def same_grid(left: tuple[TableCell, ...], right: tuple[TableCell, ...]) -> bool:
    return (
        bool(left)
        and len(left) == len(right)
        and all(
            (x.row, x.column, x.rowspan, x.colspan) == (y.row, y.column, y.rowspan, y.colspan)
            for x, y in zip(left, right, strict=True)
        )
    )


def cell_contents_shifted(
    text: str, left: tuple[TableCell, ...], right: tuple[TableCell, ...]
) -> bool:
    """段落去掉首尾空列后文字可能相同，仍需核对非空单元格的位置。"""
    return (
        left != right
        and same_grid(left, right)
        and any(
            text[x.start : x.end].strip() != text[y.start : y.end].strip()
            for x, y in zip(left, right, strict=True)
        )
    )


def compare_block_fields(
    old: str,
    new: str,
    left: tuple[TableCell, ...] | None,
    right: tuple[TableCell, ...] | None,
) -> Iterator[FieldDiff]:
    if left is None and right is None:
        yield from compare_critical_fields(old, new)
        return

    def compare(a: int, b: int, c: int, d: int) -> Iterator[FieldDiff]:
        if old[a:b] == new[c:d]:
            return
        for change in compare_critical_fields(old[a:b], new[c:d], align_insertions=True):
            yield replace(
                change,
                old_field=_shift(change.old_field, a) if change.old_field else None,
                new_field=_shift(change.new_field, c) if change.new_field else None,
            )

    if left and right and same_grid(left, right):
        for x, y in zip(left, right, strict=True):
            yield from compare(x.start, x.end, y.start, y.end)
        return
    # 结构不一致或无可靠网格时：先在各自单元格/空白边界内独立提取字段（绝不跨格拼数），
    # 再按类型和顺序扣除未变字段；数值不同的字段仍保留单侧来源，不强行跨格配对。
    old_fields = list(fields_in_block(old, 0, left))
    new_fields = list(fields_in_block(new, 0, right))
    for field_type in sorted({f.field_type for f in old_fields} | {f.field_type for f in new_fields}):
        xs = [f for f in old_fields if f.field_type == field_type]
        ys = [f for f in new_fields if f.field_type == field_type]
        matcher = difflib.SequenceMatcher(
            None,
            [(f.canonical_value, f.unit_or_currency) for f in xs],
            [(f.canonical_value, f.unit_or_currency) for f in ys],
            autojunk=False,
        )
        for tag, i, j, k, m in matcher.get_opcodes():
            if tag == "equal":
                for old_f, new_f in zip(xs[i:j], ys[k:m], strict=True):
                    if old_f.raw_text != new_f.raw_text:
                        yield FieldDiff(
                            field_type=field_type,
                            old_field=old_f,
                            new_field=new_f,
                            format_only=True,
                            explanation=(
                                f"Format-only difference in {field_type}: "
                                f"{old_f.raw_text!r} vs {new_f.raw_text!r} "
                                f"(canonical={old_f.canonical_value})"
                            ),
                        )
                continue
            for old_f in xs[i:j]:
                yield FieldDiff(
                    field_type=field_type,
                    old_field=old_f,
                    new_field=None,
                    format_only=False,
                    explanation=f"Removed {field_type}: {old_f.raw_text!r}",
                )
            for new_f in ys[k:m]:
                yield FieldDiff(
                    field_type=field_type,
                    old_field=None,
                    new_field=new_f,
                    format_only=False,
                    explanation=f"Added {field_type}: {new_f.raw_text!r}",
                )
