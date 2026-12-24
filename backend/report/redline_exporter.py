"""Restricted Word Track-Changes redline writeback (format='redline_docx') with dual-view round-trip verification (§6.3 & A10)."""

from __future__ import annotations

import copy
import difflib
import io
import tempfile
from pathlib import Path
from typing import Any

from docx import Document
from lxml import etree

from backend.adapters.docx_adapter import W_NS, W, extract_docx_dual_views
from backend.storage.db import utc_now_iso

XML_SPACE = "{http://www.w3.org/XML/1998/namespace}space"

_UNSUPPORTED_PARAGRAPH_TAGS = (
    f"{W}fldChar",
    f"{W}instrText",
    f"{W}sdt",
    f"{W}commentRangeStart",
    f"{W}commentRangeEnd",
    f"{W}drawing",
    f"{W}pict",
    f"{W}hyperlink",
)
_EXISTING_REV_TAGS = (f"{W}ins", f"{W}del", f"{W}moveFrom", f"{W}moveTo")


class RedlineUnsupportedError(ValueError):
    """Raised when inputs violate §6.3 preconditions for safe Word redline writeback."""

    def __init__(self, message: str, *, locations: list[dict[str, Any]] | None = None) -> None:
        super().__init__(message)
        self.code = "REDLINE_UNSUPPORTED"
        self.locations = locations or []


def _paragraph_plain_text(p_elem: etree._Element) -> str:
    parts: list[str] = []
    for r in p_elem.findall(f"{W}r"):
        for ch in r:
            if ch.tag == f"{W}t":
                parts.append(ch.text or "")
            elif ch.tag == f"{W}tab":
                parts.append("\t")
    return "".join(parts)


def _char_rpr_map(p_elem: etree._Element) -> list[etree._Element | None]:
    """Capture original <w:rPr> style element per character of a clean baseline paragraph."""
    rprs: list[etree._Element | None] = []
    for r in p_elem.findall(f"{W}r"):
        rpr = r.find(f"{W}rPr")
        for ch in r:
            if ch.tag == f"{W}t":
                txt = ch.text or ""
                rprs.extend([rpr] * len(txt))
            elif ch.tag == f"{W}tab":
                rprs.append(rpr)
    return rprs


def _make_run(text: str, *, rpr: etree._Element | None, is_del: bool = False) -> etree._Element:
    r = etree.Element(f"{W}r")
    if rpr is not None:
        r.append(copy.deepcopy(rpr))
    tag = f"{W}delText" if is_del else f"{W}t"
    t = etree.SubElement(r, tag)
    if text.startswith((" ", "\t")) or text.endswith((" ", "\t")) or "  " in text:
        t.set(XML_SPACE, "preserve")
    t.text = text
    return r


def _rewrite_paragraph_with_revisions(
    p_elem: etree._Element,
    old_text: str,
    new_text: str,
    *,
    author: str,
    timestamp: str,
    rev_id_counter: list[int],
) -> None:
    """Rewrite a single body paragraph in-place preserving <w:pPr> and run formatting (<w:rPr>)."""
    char_rprs = _char_rpr_map(p_elem)
    default_rpr = char_rprs[0] if char_rprs else None
    ppr = p_elem.find(f"{W}pPr")
    saved_ppr = copy.deepcopy(ppr) if ppr is not None else None

    for child in list(p_elem):
        p_elem.remove(child)
    if saved_ppr is not None:
        p_elem.append(saved_ppr)

    def next_rev_id() -> str:
        rev_id_counter[0] += 1
        return str(rev_id_counter[0])

    matcher = difflib.SequenceMatcher(None, old_text, new_text, autojunk=False)
    for tag, i1, i2, j1, j2 in matcher.get_opcodes():
        if tag == "equal":
            # Group contiguous characters sharing identical rPr identity to keep clean XML runs
            seg_start = i1
            while seg_start < i2:
                cur_rpr = char_rprs[seg_start] if seg_start < len(char_rprs) else default_rpr
                seg_end = seg_start + 1
                while seg_end < i2 and (char_rprs[seg_end] if seg_end < len(char_rprs) else default_rpr) is cur_rpr:
                    seg_end += 1
                p_elem.append(_make_run(old_text[seg_start:seg_end], rpr=cur_rpr, is_del=False))
                seg_start = seg_end

        elif tag in ("delete", "replace"):
            del_chunk = old_text[i1:i2]
            if del_chunk:
                rpr_del = char_rprs[i1] if i1 < len(char_rprs) else default_rpr
                w_del = etree.SubElement(
                    p_elem,
                    f"{W}del",
                    attrib={f"{W}id": next_rev_id(), f"{W}author": author, f"{W}date": timestamp},
                )
                w_del.append(_make_run(del_chunk, rpr=rpr_del, is_del=True))
            if tag == "replace":
                ins_chunk = new_text[j1:j2]
                if ins_chunk:
                    rpr_ins = char_rprs[i1] if i1 < len(char_rprs) else default_rpr
                    w_ins = etree.SubElement(
                        p_elem,
                        f"{W}ins",
                        attrib={f"{W}id": next_rev_id(), f"{W}author": author, f"{W}date": timestamp},
                    )
                    w_ins.append(_make_run(ins_chunk, rpr=rpr_ins, is_del=False))

        elif tag == "insert":
            ins_chunk = new_text[j1:j2]
            if ins_chunk:
                ref_idx = max(0, min(i1, len(char_rprs) - 1)) if char_rprs else 0
                rpr_ins = char_rprs[ref_idx] if char_rprs else default_rpr
                w_ins = etree.SubElement(
                    p_elem,
                    f"{W}ins",
                    attrib={f"{W}id": next_rev_id(), f"{W}author": author, f"{W}date": timestamp},
                )
                w_ins.append(_make_run(ins_chunk, rpr=rpr_ins, is_del=False))


def generate_redline_docx(
    baseline_docx_bytes: bytes,
    target_docx_bytes: bytes,
    *,
    target_view: str = "accepted",
    author: str = "VeriDiff",
) -> bytes:
    """Generate a Track-Changes redline DOCX copy from baseline A -> target B with strict §6.3 guardrails.

    Verifies dual-view round-trip before returning:
    - Reject All ('original' view) == baseline A text
    - Accept All ('accepted' view) == target B text
    """
    if target_view not in ("original", "accepted"):
        raise RedlineUnsupportedError(f"Unsupported target_view: {target_view!r}")

    doc_a = Document(io.BytesIO(baseline_docx_bytes))
    body_a = doc_a.element.body

    # Precondition 1: Baseline must NOT have unresolved tracked changes (§6.3)
    blockers: list[dict[str, Any]] = []
    for rev_tag in _EXISTING_REV_TAGS:
        if body_a.find(f".//{rev_tag}") is not None:
            blockers.append({"location": "baseline/body", "reason": f"BASELINE_HAS_UNRESOLVED_REVISION:{etree.QName(rev_tag).localname}"})
    # Check settings for documentProtection
    try:
        settings_el = doc_a.settings.element
        if settings_el.find(f".//{W}documentProtection") is not None:
            blockers.append({"location": "baseline/settings", "reason": "BASELINE_PROTECTED_DOCUMENT"})
    except AttributeError:
        pass
    if blockers:
        raise RedlineUnsupportedError(
            "Baseline DOCX contains unresolved tracked changes or document protection",
            locations=blockers,
        )

    # Extract target B text via dual-view adapter (supports target B having tracked changes resolved via target_view)
    with tempfile.TemporaryDirectory() as td:
        p_a_tmp = Path(td) / "a.docx"
        p_b_tmp = Path(td) / "b.docx"
        p_a_tmp.write_bytes(baseline_docx_bytes)
        p_b_tmp.write_bytes(target_docx_bytes)
        dual_a = extract_docx_dual_views(p_a_tmp)
        dual_b = extract_docx_dual_views(p_b_tmp)

    paras_a_xml = body_a.findall(f"{W}p")
    tables_a_xml = body_a.findall(f"{W}tbl")
    doc_b = Document(io.BytesIO(target_docx_bytes))
    tables_b_xml = doc_b.element.body.findall(f"{W}tbl")

    # Extract body-only paragraph texts from B (excluding tables)
    target_paras_all = dual_b.original_paragraphs if target_view == "original" else dual_b.accepted_paragraphs
    target_body_paras = [p.text for p in target_paras_all if not p.logical_path.startswith("body/tbl")]
    baseline_body_paras = [_paragraph_plain_text(p) for p in paras_a_xml]

    # Precondition 2: Table structural changes or paragraph count mismatch forbidden in首批 scope (§6.3)
    if len(tables_a_xml) != len(tables_b_xml):
        raise RedlineUnsupportedError(
            "Table count differs between baseline and target; structural table redline is unsupported",
            locations=[{"location": "body/tbl", "reason": "TABLE_STRUCTURE_DIFF"}],
        )
    # Also ensure table contents themselves did not change (initial redline scope covers body text paragraphs only)
    tbl_text_a = [p.text for p in dual_a.original_paragraphs if p.logical_path.startswith("body/tbl")]
    tbl_text_b = [p.text for p in target_paras_all if p.logical_path.startswith("body/tbl")]
    if tbl_text_a != tbl_text_b:
        raise RedlineUnsupportedError(
            "Table content edits are outside restricted redline_docx scope (§6.3)",
            locations=[{"location": "body/tbl", "reason": "TABLE_CONTENT_DIFF_UNSUPPORTED"}],
        )
    if len(baseline_body_paras) != len(target_body_paras):
        raise RedlineUnsupportedError(
            f"Paragraph count differs ({len(baseline_body_paras)} vs {len(target_body_paras)}); "
            "cross-paragraph inserts/deletes/moves are outside initial redline_docx scope (§6.3)",
            locations=[{"location": "body/p", "reason": "PARAGRAPH_COUNT_MISMATCH"}],
        )

    # Precondition 3: Every modified paragraph must contain ONLY ordinary safe text runs (§6.3)
    for idx, (p_el, old_t, new_t) in enumerate(zip(paras_a_xml, baseline_body_paras, target_body_paras), start=1):
        if old_t == new_t:
            continue
        for bad_tag in _UNSUPPORTED_PARAGRAPH_TAGS:
            if p_el.find(f".//{bad_tag}") is not None:
                blockers.append(
                    {
                        "location": f"body/p[{idx}]",
                        "reason": f"UNSUPPORTED_CONSTRUCT_IN_MODIFIED_PARAGRAPH:{etree.QName(bad_tag).localname}",
                    }
                )
    if blockers:
        raise RedlineUnsupportedError(
            "Modified paragraphs contain unsupported OOXML constructs (field codes, content controls, comments, or drawings)",
            locations=blockers,
        )

    # Apply Track Changes in-place on the cloned baseline document
    ts = utc_now_iso()
    rev_counter = [0]
    for p_el, old_t, new_t in zip(paras_a_xml, baseline_body_paras, target_body_paras):
        if old_t == new_t:
            continue
        _rewrite_paragraph_with_revisions(
            p_el,
            old_t,
            new_t,
            author=author,
            timestamp=ts,
            rev_id_counter=rev_counter,
        )

    buf = io.BytesIO()
    doc_a.save(buf)
    redline_bytes = buf.getvalue()

    # Mandatory dual-view round-trip self-verification (§6.3)
    with tempfile.TemporaryDirectory() as td:
        check_path = Path(td) / "redline_check.docx"
        check_path.write_bytes(redline_bytes)
        roundtrip = extract_docx_dual_views(check_path)

    expected_orig = dual_a.original_text
    expected_acc = dual_b.original_text if target_view == "original" else dual_b.accepted_text
    if roundtrip.original_text != expected_orig or roundtrip.accepted_text != expected_acc:
        raise RedlineUnsupportedError(
            "Redline dual-view round-trip verification failed; refusing to emit unverified redline",
            locations=[{"location": "body", "reason": "ROUNDTRIP_VERIFICATION_FAILED"}],
        )

    return redline_bytes


_ = W_NS
