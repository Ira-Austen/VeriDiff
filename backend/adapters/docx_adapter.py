"""DOCX OOXML dual-view ('original' and 'accepted') parser with tracked changes & paragraph merges (§3.1 & §9.2)."""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from docx import Document
from lxml import etree

from backend.pipeline.geometry import Utf16Index

W_NS = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
W = f"{{{W_NS}}}"
DOCX_ADAPTER_VERSION = "docx_adapter_v1.0"


@dataclass
class DocxNodeSpan:
    """Traces a piece of extracted text back to its exact OOXML node and view offsets."""

    logical_path: str
    revision_kind: str  # "normal" | "ins" | "del" | "moveFrom" | "moveTo"
    revision_id: str | None
    author: str | None
    text: str
    char_start: int
    char_end: int
    utf16_start: int
    utf16_end: int


@dataclass
class DocxParagraphView:
    logical_path: str
    text: str
    spans: list[DocxNodeSpan] = field(default_factory=list)


@dataclass
class DocxDualViewResult:
    """Dual-view extraction result preserving both original and accepted views (§3.1)."""

    original_paragraphs: list[DocxParagraphView]
    accepted_paragraphs: list[DocxParagraphView]
    headers: dict[str, dict[str, str]]  # part_name -> {"original": ..., "accepted": ...}
    footers: dict[str, dict[str, str]]
    has_tracked_changes: bool
    revision_count: int
    embedded_image_count: int
    textbox_count: int
    gaps: list[dict[str, Any]]

    @property
    def original_text(self) -> str:
        return "\n".join(p.text for p in self.original_paragraphs)

    @property
    def accepted_text(self) -> str:
        return "\n".join(p.text for p in self.accepted_paragraphs)


def _is_paragraph_mark_deleted(p_elem: etree._Element) -> bool:
    """Detect <w:pPr><w:rPr><w:del .../></w:rPr></w:pPr> indicating paragraph merge in accepted view (§3.1)."""
    ppr = p_elem.find(f"{W}pPr")
    if ppr is None:
        return False
    rpr = ppr.find(f"{W}rPr")
    if rpr is None:
        return False
    return rpr.find(f"{W}del") is not None


def _is_row_deleted(tr_elem: etree._Element) -> bool:
    trpr = tr_elem.find(f"{W}trPr")
    return trpr is not None and trpr.find(f"{W}del") is not None


def _is_row_inserted(tr_elem: etree._Element) -> bool:
    trpr = tr_elem.find(f"{W}trPr")
    return trpr is not None and trpr.find(f"{W}ins") is not None


def _extract_run_text(r_elem: etree._Element, *, include_del_text: bool) -> str:
    parts: list[str] = []
    for child in r_elem:
        tag = child.tag
        if (tag == f"{W}t" and not include_del_text) or (
            tag == f"{W}delText" and include_del_text
        ):
            parts.append(child.text or "")
        elif tag == f"{W}tab":
            parts.append("\t")
        elif tag in (f"{W}br", f"{W}cr"):
            parts.append("\n")
    return "".join(parts)


def _walk_paragraph_nodes(
    elem: etree._Element,
    *,
    view: str,  # "original" | "accepted"
    base_path: str,
    rev_kind: str = "normal",
    rev_id: str | None = None,
    author: str | None = None,
    out_fragments: list[tuple[str, str, str | None, str | None, str]],
    stats: dict[str, int],
    gaps: list[dict[str, Any]],
) -> None:
    """Recursively walk paragraph XML children respecting tracked changes and nested structures."""
    for idx, child in enumerate(elem, start=1):
        tag = child.tag

        if tag == f"{W}r":
            # Check for embedded images or textboxes inside run
            if child.find(f".//{W}drawing") is not None or child.find(f".//{W}pict") is not None:
                stats["embedded_images"] += 1
            txbx = child.find(f".//{W}txbxContent")
            if txbx is not None:
                stats["textboxes"] += 1
                gaps.append(
                    {
                        "logical_path": f"{base_path}/r[{idx}]/txbxContent",
                        "reason": "TEXTBOX_PARTIAL_SUPPORT_NEEDS_REVIEW",
                    }
                )

            if rev_kind in ("del", "moveFrom"):
                if view == "original":
                    txt = _extract_run_text(child, include_del_text=True)
                    if not txt:
                        txt = _extract_run_text(child, include_del_text=False)
                    if txt:
                        out_fragments.append((f"{base_path}/r[{idx}]", rev_kind, rev_id, author, txt))
            elif rev_kind in ("ins", "moveTo"):
                if view == "accepted":
                    txt = _extract_run_text(child, include_del_text=False)
                    if txt:
                        out_fragments.append((f"{base_path}/r[{idx}]", rev_kind, rev_id, author, txt))
            else:
                txt = _extract_run_text(child, include_del_text=False)
                if txt:
                    out_fragments.append((f"{base_path}/r[{idx}]", "normal", None, None, txt))

        elif tag == f"{W}ins":
            stats["revisions"] += 1
            if rev_kind in ("del", "moveFrom"):
                gaps.append({"logical_path": f"{base_path}/ins[{idx}]", "reason": "NESTED_REVISION_CONFLICT"})
            _walk_paragraph_nodes(
                child,
                view=view,
                base_path=f"{base_path}/ins[{idx}]",
                rev_kind="ins",
                rev_id=child.get(f"{W}id"),
                author=child.get(f"{W}author"),
                out_fragments=out_fragments,
                stats=stats,
                gaps=gaps,
            )

        elif tag == f"{W}del":
            stats["revisions"] += 1
            if rev_kind in ("ins", "moveTo"):
                gaps.append({"logical_path": f"{base_path}/del[{idx}]", "reason": "NESTED_REVISION_CONFLICT"})
            _walk_paragraph_nodes(
                child,
                view=view,
                base_path=f"{base_path}/del[{idx}]",
                rev_kind="del",
                rev_id=child.get(f"{W}id"),
                author=child.get(f"{W}author"),
                out_fragments=out_fragments,
                stats=stats,
                gaps=gaps,
            )

        elif tag == f"{W}moveFrom":
            stats["revisions"] += 1
            _walk_paragraph_nodes(
                child,
                view=view,
                base_path=f"{base_path}/moveFrom[{idx}]",
                rev_kind="moveFrom",
                rev_id=child.get(f"{W}id"),
                author=child.get(f"{W}author"),
                out_fragments=out_fragments,
                stats=stats,
                gaps=gaps,
            )

        elif tag == f"{W}moveTo":
            stats["revisions"] += 1
            _walk_paragraph_nodes(
                child,
                view=view,
                base_path=f"{base_path}/moveTo[{idx}]",
                rev_kind="moveTo",
                rev_id=child.get(f"{W}id"),
                author=child.get(f"{W}author"),
                out_fragments=out_fragments,
                stats=stats,
                gaps=gaps,
            )

        elif tag in (f"{W}hyperlink", f"{W}smartTag", f"{W}sdt", f"{W}sdtContent"):
            _walk_paragraph_nodes(
                child,
                view=view,
                base_path=f"{base_path}/{etree.QName(tag).localname}[{idx}]",
                rev_kind=rev_kind,
                rev_id=rev_id,
                author=author,
                out_fragments=out_fragments,
                stats=stats,
                gaps=gaps,
            )


def _extract_container_paragraphs(
    container_elem: etree._Element,
    *,
    view: str,
    prefix: str,
    stats: dict[str, int],
    gaps: list[dict[str, Any]],
) -> list[DocxParagraphView]:
    """Extract paragraphs & tables from a body/header/footer XML container for a specific view."""
    paragraphs: list[DocxParagraphView] = []
    pending_merge_fragments: list[tuple[str, str, str | None, str | None, str]] | None = None
    pending_merge_path: str | None = None

    p_counter = 0
    tbl_counter = 0

    for child in container_elem:
        if child.tag == f"{W}p":
            p_counter += 1
            p_path = f"{prefix}/p[{p_counter}]"
            frags: list[tuple[str, str, str | None, str | None, str]] = []
            _walk_paragraph_nodes(
                child,
                view=view,
                base_path=p_path,
                out_fragments=frags,
                stats=stats,
                gaps=gaps,
            )

            mark_deleted = _is_paragraph_mark_deleted(child)
            if mark_deleted:
                stats["revisions"] += 1

            if view == "accepted":
                if pending_merge_fragments is not None:
                    pending_merge_fragments.extend(frags)
                    frags = pending_merge_fragments
                    p_path = f"{pending_merge_path}+{p_path}"
                    pending_merge_fragments = None
                    pending_merge_path = None
                if mark_deleted:
                    pending_merge_fragments = frags
                    pending_merge_path = p_path
                    continue

            paragraphs.append(_build_paragraph_view(p_path, frags))

        elif child.tag == f"{W}tbl":
            if pending_merge_fragments is not None and pending_merge_path is not None:
                paragraphs.append(_build_paragraph_view(pending_merge_path, pending_merge_fragments))
                pending_merge_fragments = None
                pending_merge_path = None

            tbl_counter += 1
            for r_idx, tr in enumerate(child.findall(f"{W}tr"), start=1):
                if _is_row_deleted(tr):
                    stats["revisions"] += 1
                    if view == "accepted":
                        continue
                if _is_row_inserted(tr):
                    stats["revisions"] += 1
                    if view == "original":
                        continue
                row_cells: list[str] = []
                cell_frags: list[tuple[str, str, str | None, str | None, str]] = []
                for c_idx, tc in enumerate(tr.findall(f"{W}tc"), start=1):
                    tc_path = f"{prefix}/tbl[{tbl_counter}]/tr[{r_idx}]/tc[{c_idx}]"
                    tc_paras = _extract_container_paragraphs(
                        tc, view=view, prefix=tc_path, stats=stats, gaps=gaps
                    )
                    cell_text = " ".join(tp.text for tp in tc_paras)
                    row_cells.append(cell_text)
                    cell_frags.append((tc_path, "normal", None, None, cell_text))
                row_path = f"{prefix}/tbl[{tbl_counter}]/tr[{r_idx}]"
                row_text = "\t".join(row_cells)
                paragraphs.append(DocxParagraphView(logical_path=row_path, text=row_text, spans=[]))

    if pending_merge_fragments is not None and pending_merge_path is not None:
        paragraphs.append(_build_paragraph_view(pending_merge_path, pending_merge_fragments))

    return paragraphs


def _build_paragraph_view(
    logical_path: str, fragments: list[tuple[str, str, str | None, str | None, str]]
) -> DocxParagraphView:
    full_text = "".join(f[4] for f in fragments)
    utf16 = Utf16Index(full_text)
    spans: list[DocxNodeSpan] = []
    cursor = 0
    for path, rev_kind, rev_id, author, txt in fragments:
        start = cursor
        end = cursor + len(txt)
        u16_start, u16_end = utf16.span(start, end)
        spans.append(
            DocxNodeSpan(
                logical_path=path,
                revision_kind=rev_kind,
                revision_id=rev_id,
                author=author,
                text=txt,
                char_start=start,
                char_end=end,
                utf16_start=u16_start,
                utf16_end=u16_end,
            )
        )
        cursor = end
    return DocxParagraphView(logical_path=logical_path, text=full_text, spans=spans)


def extract_docx_dual_views(docx_path: Path | str) -> DocxDualViewResult:
    """Parse a DOCX file into both 'original' and 'accepted' views without using naive paragraph.text (§3.1)."""
    doc = Document(str(docx_path))
    body_elem = doc.element.body

    orig_stats = {"revisions": 0, "embedded_images": 0, "textboxes": 0}
    acc_stats = {"revisions": 0, "embedded_images": 0, "textboxes": 0}
    gaps: list[dict[str, Any]] = []

    orig_paras = _extract_container_paragraphs(
        body_elem, view="original", prefix="body", stats=orig_stats, gaps=gaps
    )
    acc_paras = _extract_container_paragraphs(
        body_elem, view="accepted", prefix="body", stats=acc_stats, gaps=[]
    )

    headers: dict[str, dict[str, str]] = {}
    footers: dict[str, dict[str, str]] = {}
    for s_idx, section in enumerate(doc.sections, start=1):
        if section.header is not None and not section.header.is_linked_to_previous:
            h_orig = _extract_container_paragraphs(
                section.header._element, view="original", prefix=f"header[{s_idx}]", stats=orig_stats, gaps=[]
            )
            h_acc = _extract_container_paragraphs(
                section.header._element, view="accepted", prefix=f"header[{s_idx}]", stats=acc_stats, gaps=[]
            )
            h_o_txt = "\n".join(p.text for p in h_orig).strip()
            h_a_txt = "\n".join(p.text for p in h_acc).strip()
            if h_o_txt or h_a_txt:
                headers[f"section_{s_idx}"] = {"original": h_o_txt, "accepted": h_a_txt}

        if section.footer is not None and not section.footer.is_linked_to_previous:
            f_orig = _extract_container_paragraphs(
                section.footer._element, view="original", prefix=f"footer[{s_idx}]", stats=orig_stats, gaps=[]
            )
            f_acc = _extract_container_paragraphs(
                section.footer._element, view="accepted", prefix=f"footer[{s_idx}]", stats=acc_stats, gaps=[]
            )
            f_o_txt = "\n".join(p.text for p in f_orig).strip()
            f_a_txt = "\n".join(p.text for p in f_acc).strip()
            if f_o_txt or f_a_txt:
                footers[f"section_{s_idx}"] = {"original": f_o_txt, "accepted": f_a_txt}

    rev_count = max(orig_stats["revisions"], acc_stats["revisions"])
    return DocxDualViewResult(
        original_paragraphs=orig_paras,
        accepted_paragraphs=acc_paras,
        headers=headers,
        footers=footers,
        has_tracked_changes=rev_count > 0,
        revision_count=rev_count,
        embedded_image_count=max(orig_stats["embedded_images"], acc_stats["embedded_images"]),
        textbox_count=max(orig_stats["textboxes"], acc_stats["textboxes"]),
        gaps=gaps,
    )
