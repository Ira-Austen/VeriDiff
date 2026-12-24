"""Cross-format diff engine: independent header/footer channel, cross-page stitching, moves, and diff-inside-moves (§3.5)."""

from __future__ import annotations

import difflib
from bisect import bisect_right
from collections import Counter
from collections.abc import Collection
from dataclasses import dataclass, field
from functools import cached_property
from operator import itemgetter
from typing import Any

from backend.pipeline.fields import FieldDiff, join_score_lines
from backend.pipeline.geometry import Utf16Index
from backend.pipeline.metrics import count_unique_diff_events
from backend.pipeline.table_fields import (
    TableCell,
    align_table_breaks,
    cell_contents_shifted,
    compare_block_fields,
)


@dataclass
class PageTextUnit:
    page_index: int  # 1-based
    text: str


@dataclass
class HeaderFooterItem:
    page_index: int
    position: str  # "header" | "footer" | "page_number"
    text: str
    region: dict[str, Any] = field(default_factory=dict)

    def anchor(self, side: str, input_id: str) -> dict:
        return {
            "side": side, "input_id": input_id, "unit_index": self.page_index,
            "logical_path": self.position, "granularity": "region" if self.region else "line",
            **self.region,
        }


@dataclass
class StitchedDocument:
    body_text: str
    paragraphs: list[tuple[str, int, int, int]]  # (para_text, start_in_body, end_in_body, first_page_index)
    header_footer_items: list[HeaderFooterItem]
    page_spans: list[tuple[int, int, int]]  # (page_index, body_start, body_end)
    regions: list[tuple[int, int, int, dict]] = field(default_factory=list)
    barriers: list[tuple[int, int]] = field(default_factory=list)
    physical_pages: tuple[int, ...] = ()
    tables: dict[int, tuple[TableCell, ...]] = field(default_factory=dict)
    table_groups: list[list[int]] = field(default_factory=list)  # 解析器确认的同表段落序号

    def anchors(self, side: str, input_id: str, start: int, end: int) -> list[dict]:
        """正文与字段共用物理页映射，区块级框只标为区域。"""
        spans = self.regions or self.page_spans
        first = bisect_right(spans, start, key=itemgetter(2))
        anchors = []
        for i in range(first, len(spans)):
            page, lower, upper, *source = spans[i]
            if lower >= end:
                break
            lo, hi = max(lower, start), min(upper, end)
            if lo >= hi:
                continue
            u16_start, u16_end = self.utf16.span(lo, hi)
            region = source[0] if source else {}
            if lower in self.tables and lo == start and hi == end:
                for cell in self.tables[lower]:
                    if lower + cell.start <= lo and hi <= lower + cell.end:
                        region = {**region, "logical_path": region["logical_path"] + cell.address}
                        break
            anchors.append({
                "side": side, "input_id": input_id, "unit_index": page,
                "char_start": lo, "char_end": hi, "utf16_start": u16_start, "utf16_end": u16_end,
                "granularity": "region" if source else "paragraph",
                **region,
            })
        return anchors

    @cached_property
    def utf16(self) -> Utf16Index:
        return Utf16Index(self.body_text)


@dataclass
class DiffEvidenceRecord:
    evidence_id: str
    event_id: str
    parent_evidence_id: str | None
    channel: str  # "text" | "header_footer" | "critical_fields"
    evidence_type: str  # "DIFF_ADD" | "DIFF_DEL" | "DIFF_MOD" | "DIFF_MOVE" | "FIELD_DIFF"
    field_name: str | None
    old_text: str | None
    new_text: str | None
    explanation: str
    anchors: list[dict[str, Any]] = field(default_factory=list)
    metadata: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "evidence_id": self.evidence_id,
            "event_id": self.event_id,
            "parent_evidence_id": self.parent_evidence_id,
            "channel": self.channel,
            "evidence_type": self.evidence_type,
            "field_name": self.field_name,
            "old_text": self.old_text,
            "new_text": self.new_text,
            "explanation": self.explanation,
            "anchors": self.anchors,
            "source_info": self.metadata,
        }


@dataclass
class PairDiffResult:
    evidence: list[DiffEvidenceRecord]
    header_footer_a: list[HeaderFooterItem]
    header_footer_b: list[HeaderFooterItem]
    unique_event_counts: dict[str, int]
    ambiguous_move_count: int


def build_plain_stitched_document(pages: list[PageTextUnit]) -> StitchedDocument:
    """将纯文本或原生结构化单元直接封装为 StitchedDocument，不做启发式页眉剥离或跨页拼句。"""
    if not pages:
        return StitchedDocument(body_text="", paragraphs=[], header_footer_items=[], page_spans=[])

    body_parts: list[str] = []
    para_records: list[tuple[str, int, int, int]] = []
    page_char_ranges: dict[int, list[int]] = {}
    cursor = 0

    for page in pages:
        lines = join_score_lines([raw_line.strip() for raw_line in page.text.splitlines() if raw_line.strip()])
        for line in lines:
            if body_parts:
                body_parts.append("\n")
                cursor += 1
            start = cursor
            body_parts.append(line)
            cursor += len(line)
            para_records.append((line, start, cursor, page.page_index))
            bounds = page_char_ranges.setdefault(page.page_index, [start, cursor])
            bounds[1] = cursor

    page_spans = [(pg, bounds[0], bounds[1]) for pg, bounds in sorted(page_char_ranges.items())]
    return StitchedDocument(
        body_text="".join(body_parts),
        paragraphs=para_records,
        header_footer_items=[],
        page_spans=page_spans,
    )


def _block_similarity(a: str, b: str) -> float:
    if not a or not b:
        return 0.0
    return difflib.SequenceMatcher(None, a, b, autojunk=False).ratio()


def _align_replace_monotone(
    texts_a: list[str],
    texts_b: list[str],
    i1: int,
    i2: int,
    j1: int,
    j2: int,
    *,
    min_align_sim: float = 0.50,
) -> tuple[list[tuple[list[int], list[int]]], list[int], list[int]]:
    """DP monotone sequence alignment inside a replace hunk so in-order edits stay DIFF_MOD, not false moves."""
    n = i2 - i1
    m = j2 - j1
    sim_mat = [
        [_block_similarity(texts_a[i1 + r], texts_b[j1 + c]) for c in range(m)]
        for r in range(n)
    ]

    # Exclude ties where an identical/near-identical duplicate has multiple ambiguous targets
    ambiguous_rows: set[int] = set()
    ambiguous_cols: set[int] = set()
    for r in range(n):
        hi = sorted([sim_mat[r][c] for c in range(m) if sim_mat[r][c] >= min_align_sim], reverse=True)
        if len(hi) >= 2 and (hi[0] - hi[1]) <= 0.02:
            ambiguous_rows.add(r)
    for c in range(m):
        hi = sorted([sim_mat[r][c] for r in range(n) if sim_mat[r][c] >= min_align_sim], reverse=True)
        if len(hi) >= 2 and (hi[0] - hi[1]) <= 0.02:
            ambiguous_cols.add(c)

    # DP maximizing total aligned similarity weight in strictly increasing order
    dp = [[0.0] * (m + 1) for _ in range(n + 1)]
    bt = [[0] * (m + 1) for _ in range(n + 1)]  # 1=diag(match), 2=up(del), 3=left(ins)
    for r in range(1, n + 1):
        for c in range(1, m + 1):
            best = dp[r - 1][c]
            choice = 2
            if dp[r][c - 1] > best:
                best = dp[r][c - 1]
                choice = 3
            s = sim_mat[r - 1][c - 1]
            if (
                s >= min_align_sim
                and (r - 1) not in ambiguous_rows
                and (c - 1) not in ambiguous_cols
                and dp[r - 1][c - 1] + s > best
            ):
                best = dp[r - 1][c - 1] + s
                choice = 1
            dp[r][c] = best
            bt[r][c] = choice

    aligned: list[tuple[list[int], list[int]]] = []
    used_r: set[int] = set()
    used_c: set[int] = set()
    r, c = n, m
    while r > 0 and c > 0:
        if bt[r][c] == 1:
            aligned.append(([i1 + r - 1], [j1 + c - 1]))
            used_r.add(r - 1)
            used_c.add(c - 1)
            r -= 1
            c -= 1
        elif bt[r][c] == 2:
            r -= 1
        else:
            c -= 1
    aligned.reverse()

    unmatched_a = [i1 + idx for idx in range(n) if idx not in used_r]
    unmatched_b = [j1 + idx for idx in range(m) if idx not in used_c]
    return aligned, unmatched_a, unmatched_b


def _changed_margins(
    left: StitchedDocument, right: StitchedDocument,
) -> tuple[list[HeaderFooterItem], list[HeaderFooterItem]]:
    """同范围的物理页按页比较，分页不对应时只区分页眉和页脚。"""
    by_page = bool(left.physical_pages) and left.physical_pages == right.physical_pages

    def key(item: HeaderFooterItem) -> tuple[int, str, str]:
        return item.page_index if by_page else 0, item.position, item.text

    def changed(doc: StitchedDocument, other: StitchedDocument) -> list[HeaderFooterItem]:
        existing = Counter(key(item) for item in other.header_footer_items)
        unmatched = []
        for item in doc.header_footer_items:
            if item.position == "page_number":
                continue
            if not existing[key(item)]:
                unmatched.append(item)
            elif by_page:
                existing[key(item)] -= 1
        return unmatched

    return changed(left, right), changed(right, left)


def diff_stitched_documents(
    doc_a: StitchedDocument,
    doc_b: StitchedDocument,
    *,
    input_a_id: str = "in_a",
    input_b_id: str = "in_b",
    channels: Collection[str] = ("text", "critical_fields", "header_footer"),
    detect_moves: bool = True,
    diff_inside_moves: bool = True,
    min_move_chars: int = 12,
    min_move_similarity: float = 0.65,
    ambiguity_margin: float = 0.02,
) -> PairDiffResult:
    """Align blocks, detect unambiguous moves + internal edits, extract critical fields, and compare header/footer (§3.5)."""
    compare_body = "text" in channels or "critical_fields" in channels
    paras_a, paras_b = [], []
    removed_rows, added_rows = [], []
    tables_a, tables_b = doc_a.tables, doc_b.tables
    opcodes = []
    if compare_body:
        left, right = align_table_breaks(doc_a, doc_b)
        paras_a, paras_b = left.paragraphs, right.paragraphs
        removed_rows, added_rows = left.one_sided, right.one_sided
        tables_a, tables_b = left.tables, right.tables
        opcodes = difflib.SequenceMatcher(None, left.keys, right.keys, autojunk=False).get_opcodes()
    texts_a = [p[0] for p in paras_a]
    texts_b = [p[0] for p in paras_b]

    deleted_indices: list[int] = []
    inserted_indices: list[int] = []
    aligned_replaces: list[tuple[list[int], list[int]]] = []

    for tag, i1, i2, j1, j2 in opcodes:
        if tag == "equal":
            if tables_a and tables_b:
                for i, j in zip(range(i1, i2), range(j1, j2), strict=True):
                    left_cells = tables_a.get(paras_a[i][1])
                    right_cells = tables_b.get(paras_b[j][1])
                    # 同一整表片段按位置配对，金额等实际内容仍须独立核对。
                    if texts_a[i] != texts_b[j] or (
                        left_cells and right_cells and left_cells != right_cells
                    ):
                        aligned_replaces.append(([i], [j]))
            continue
        if tag == "delete":
            deleted_indices.extend(range(i1, i2))
        elif tag == "insert":
            inserted_indices.extend(range(j1, j2))
        elif tag == "replace":
            # Monotone DP alignment keeps in-order modified clauses as DIFF_MOD,
            # leaving out-of-order / ambiguous blocks in the move/del/ins pool (§3.5)
            hunk_aligned, hunk_del, hunk_ins = _align_replace_monotone(
                texts_a, texts_b, i1, i2, j1, j2
            )
            aligned_replaces.extend(hunk_aligned)
            if (
                not hunk_aligned and len(hunk_del) != len(hunk_ins)
                and not any(paras_a[i][1] in tables_a for i in hunk_del)
                and not any(paras_b[i][1] in tables_b for i in hunk_ins)
                and not any(paras_a[i1][1] <= lo < paras_a[i2 - 1][2] for lo, _ in doc_a.barriers)
                and not any(paras_b[j1][1] <= lo < paras_b[j2 - 1][2] for lo, _ in doc_b.barriers)
            ):
                joined_a = "".join(texts_a[i1:i2])
                joined_b = "".join(texts_b[j1:j2])
                if _block_similarity(joined_a, joined_b) >= 0.45:
                    aligned_replaces.append((hunk_del, hunk_ins))
                    continue
            deleted_indices.extend(hunk_del)
            inserted_indices.extend(hunk_ins)

    evidence: list[DiffEvidenceRecord] = []
    ev_counter = 0
    evt_counter = 0

    def next_ev_id() -> str:
        nonlocal ev_counter
        ev_counter += 1
        return f"ev_{ev_counter:04d}"

    def next_evt_id() -> str:
        nonlocal evt_counter
        evt_counter += 1
        return f"chg_{evt_counter:04d}"

    # Secondary Move Detection with strict 1-to-1 disambiguation (§3.5 & A04)
    confirmed_moves: list[tuple[int, int, float]] = []
    ambiguous_del: dict[int, list[int]] = {}
    ambiguous_ins: dict[int, list[int]] = {}

    if detect_moves and deleted_indices and inserted_indices:
        # Compute candidate scores for blocks meeting length threshold
        del_candidates: dict[int, list[tuple[int, float]]] = {}
        ins_candidates: dict[int, list[tuple[int, float]]] = {}

        for ia in deleted_indices:
            if len(texts_a[ia]) < min_move_chars:
                continue
            for ib in inserted_indices:
                if len(texts_b[ib]) < min_move_chars:
                    continue
                sim = _block_similarity(texts_a[ia], texts_b[ib])
                if sim >= min_move_similarity:
                    del_candidates.setdefault(ia, []).append((ib, sim))
                    ins_candidates.setdefault(ib, []).append((ia, sim))

        # Detect ambiguity ties (e.g. duplicate short sentences appearing multiple times -> A04)
        for ia, cands in del_candidates.items():
            cands.sort(key=lambda x: -x[1])
            if len(cands) >= 2 and (cands[0][1] - cands[1][1]) <= ambiguity_margin:
                ambiguous_del[ia] = [c[0] for c in cands]
        for ib, cands in ins_candidates.items():
            cands.sort(key=lambda x: -x[1])
            if len(cands) >= 2 and (cands[0][1] - cands[1][1]) <= ambiguity_margin:
                ambiguous_ins[ib] = [c[0] for c in cands]

        # Greedily accept unambiguous 1-to-1 move pairs by descending similarity
        all_pairs: list[tuple[float, int, int]] = []
        for ia, cands in del_candidates.items():
            if ia in ambiguous_del:
                continue
            for ib, sim in cands:
                if ib in ambiguous_ins:
                    continue
                all_pairs.append((sim, ia, ib))
        all_pairs.sort(key=lambda x: -x[0])

        used_del: set[int] = set()
        used_ins: set[int] = set()
        for sim, ia, ib in all_pairs:
            if ia not in used_del and ib not in used_ins:
                confirmed_moves.append((ia, ib, sim))
                used_del.add(ia)
                used_ins.add(ib)

        deleted_indices = [ia for ia in deleted_indices if ia not in used_del]
        inserted_indices = [ib for ib in inserted_indices if ib not in used_ins]

    def field_anchors(change: FieldDiff, start_a: int, start_b: int) -> list[dict]:
        anchors = []
        for doc, side, input_id, base, value in (
            (doc_a, "A", input_a_id, start_a, change.old_field),
            (doc_b, "B", input_b_id, start_b, change.new_field),
        ):
            if value:
                anchors.extend(doc.anchors(side, input_id, base + value.char_start, base + value.char_end))
        return anchors

    def add_change(change: DiffEvidenceRecord, start_a: int = 0, start_b: int = 0) -> None:
        evidence.append(change)
        if "critical_fields" not in channels:
            return
        for fd in compare_block_fields(
            change.old_text or "", change.new_text or "",
            tables_a.get(start_a) if change.old_text is not None else None,
            tables_b.get(start_b) if change.new_text is not None else None,
        ):
            metadata = {"format_only": fd.format_only}
            if change.parent_evidence_id:
                metadata["inside_move"] = True
            evidence.append(
                DiffEvidenceRecord(
                    evidence_id=next_ev_id(),
                    event_id=change.event_id,
                    parent_evidence_id=change.evidence_id if "text" in channels else None,
                    channel="critical_fields",
                    evidence_type="FIELD_DIFF",
                    field_name=fd.field_type,
                    old_text=fd.old_field.raw_text if fd.old_field else None,
                    new_text=fd.new_field.raw_text if fd.new_field else None,
                    explanation=fd.explanation,
                    anchors=field_anchors(fd, start_a, start_b),
                    metadata=metadata,
                )
            )

    def content_changed(old: str, new: str, start_a: int, start_b: int) -> bool:
        return old != new or cell_contents_shifted(
            old, tables_a.get(start_a, ()), tables_b.get(start_b, ()),
        )

    # 1. Emit aligned modifications + linked critical fields sharing event_id
    for idxs_a, idxs_b in aligned_replaces:
        old_t = "\n".join(texts_a[i] for i in idxs_a)
        new_t = "\n".join(texts_b[j] for j in idxs_b)
        start_a, start_b = paras_a[idxs_a[0]][1], paras_b[idxs_b[0]][1]
        if not content_changed(old_t, new_t, start_a, start_b):
            continue
        evt_id = next_evt_id()
        mod_ev_id = next_ev_id()
        anc_a = doc_a.anchors("A", input_a_id, start_a, paras_a[idxs_a[-1]][2])
        anc_b = doc_b.anchors("B", input_b_id, start_b, paras_b[idxs_b[-1]][2])
        add_change(
            DiffEvidenceRecord(
                evidence_id=mod_ev_id,
                event_id=evt_id,
                parent_evidence_id=None,
                channel="text",
                evidence_type="DIFF_MOD",
                field_name=None,
                old_text=old_t,
                new_text=new_t,
                explanation=(
                    "表格文字相同，单元格内的内容位置发生变化。"
                    if old_t == new_t else "对齐段落内容有修改"
                ),
                anchors=anc_a + anc_b,
            ),
            start_a, start_b,
        )

    # 2. Emit confirmed DIFF_MOVE parent + internal DIFF_MOD & critical fields if modified (§3.5 & A04)
    for ia, ib, sim in confirmed_moves:
        old_t = texts_a[ia]
        new_t = texts_b[ib]
        start_a, start_b = paras_a[ia][1], paras_b[ib][1]
        modified = content_changed(old_t, new_t, start_a, start_b)
        move_evt_id = next_evt_id()
        move_ev_id = next_ev_id()
        anc_a = doc_a.anchors("A", input_a_id, paras_a[ia][1], paras_a[ia][2])
        anc_b = doc_b.anchors("B", input_b_id, paras_b[ib][1], paras_b[ib][2])
        evidence.append(
            DiffEvidenceRecord(
                evidence_id=move_ev_id,
                event_id=move_evt_id,
                parent_evidence_id=None,
                channel="text",
                evidence_type="DIFF_MOVE",
                field_name=None,
                old_text=old_t,
                new_text=new_t,
                explanation=f"段落位置移动（相似度 {sim * 100:.1f}%）",
                anchors=anc_a + anc_b,
                metadata={"similarity": round(sim, 4), "modified_inside_move": modified},
            )
        )
        if diff_inside_moves and modified:
            inner_evt_id = next_evt_id()
            inner_mod_id = next_ev_id()
            add_change(
                DiffEvidenceRecord(
                    evidence_id=inner_mod_id,
                    event_id=inner_evt_id,
                    parent_evidence_id=move_ev_id,
                    channel="text",
                    evidence_type="DIFF_MOD",
                    field_name=None,
                    old_text=old_t,
                    new_text=new_t,
                    explanation=(
                        "表格移动后，单元格内的内容位置也发生变化。"
                        if old_t == new_t else "移动段落内存在文字修改"
                    ),
                    anchors=anc_a + anc_b,
                ),
                start_a, start_b,
            )

    # 已按唯一行名核实的增删不参与段落相似度配对和移动检测。
    def single_sided(indices, paragraphs, rows):
        for index in indices:
            yield index, paragraphs[index]
        for row in rows:
            yield None, row

    # 3. Emit remaining deletions (including ambiguous move candidates left unmerged per A04)
    for ia, (old_t, start_a, end_a, _) in single_sided(deleted_indices, paras_a, removed_rows):
        anc_a = doc_a.anchors("A", input_a_id, start_a, end_a)
        meta: dict[str, Any] = {}
        expl = "该段落已删除"
        if ia in ambiguous_del:
            meta["ambiguous_move_candidates"] = ambiguous_del[ia]
            expl = "该段落已删除（存在多个近似候选，未强行配对移动）"
        add_change(
            DiffEvidenceRecord(
                evidence_id=next_ev_id(),
                event_id=next_evt_id(),
                parent_evidence_id=None,
                channel="text",
                evidence_type="DIFF_DEL",
                field_name=None,
                old_text=old_t,
                new_text=None,
                explanation=expl,
                anchors=anc_a,
                metadata=meta,
            ),
            start_a=start_a,
        )

    # 4. Emit remaining insertions
    for ib, (new_t, start_b, end_b, _) in single_sided(inserted_indices, paras_b, added_rows):
        anc_b = doc_b.anchors("B", input_b_id, start_b, end_b)
        meta = {}
        expl = "该段落为新增内容"
        if ib in ambiguous_ins:
            meta["ambiguous_move_candidates"] = ambiguous_ins[ib]
            expl = "该段落为新增内容（存在多个近似候选，未强行配对移动）"
        add_change(
            DiffEvidenceRecord(
                evidence_id=next_ev_id(),
                event_id=next_evt_id(),
                parent_evidence_id=None,
                channel="text",
                evidence_type="DIFF_ADD",
                field_name=None,
                old_text=None,
                new_text=new_t,
                explanation=expl,
                anchors=anc_b,
                metadata=meta,
            ),
            start_b=start_b,
        )

    # 5. Independent header_footer channel comparison (§3.5)
    hf_a, hf_b = _changed_margins(doc_a, doc_b) if "header_footer" in channels else ([], [])
    if hf_a or hf_b:
        evidence.append(
            DiffEvidenceRecord(
                evidence_id=next_ev_id(),
                event_id=next_evt_id(),
                parent_evidence_id=None,
                channel="header_footer",
                evidence_type="DIFF_MOD" if hf_a and hf_b else ("DIFF_ADD" if hf_b else "DIFF_DEL"),
                field_name=None,
                old_text="\n".join(dict.fromkeys(item.text for item in hf_a)) or None,
                new_text="\n".join(dict.fromkeys(item.text for item in hf_b)) or None,
                explanation="页眉或页脚的文字、所在页或位置发生变化，请对照原页标注。",
                anchors=[
                    *[item.anchor("A", input_a_id) for item in hf_a],
                    *[item.anchor("B", input_b_id) for item in hf_b],
                ],
                metadata={
                    "header_footer_count_a": len(doc_a.header_footer_items),
                    "header_footer_count_b": len(doc_b.header_footer_items),
                },
            )
        )

    # 仅查字段时仍按原事件统计增删改，但不发布未选中的正文或悬空父引用。
    visible = [e for e in evidence if e.channel in channels]
    event_ids = {e.event_id for e in visible}
    counts = count_unique_diff_events([e.to_dict() for e in evidence if e.event_id in event_ids])
    return PairDiffResult(
        evidence=visible,
        header_footer_a=doc_a.header_footer_items,
        header_footer_b=doc_b.header_footer_items,
        unique_event_counts=counts,
        ambiguous_move_count=len(ambiguous_del) + len(ambiguous_ins),
    )
