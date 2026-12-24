"""GB/T 33190 OFD container audit adapter: page count, PageBox, missing-font & seal gaps (§3.1 & A10).

OFD body text, tables, headers/footers, and reading order are delegated to MinerU + DocVortex;
this module only inspects container-level audit invariants not emitted by DocVortex.
"""

from __future__ import annotations

import posixpath
import zipfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from lxml import etree

OFD_ADAPTER_VERSION = "ofd_audit_v2.0"
_COMMON_SYSTEM_FONTS = {
    "simsun", "宋体", "simhei", "黑体", "fangsong", "仿宋", "kaiti", "楷体",
    "arial", "times new roman", "helvetica", "sans-serif", "serif",
}
_MM_TO_PT = 72.0 / 25.4
_DEFAULT_PAGE_SIZE_PT = (595.0, 842.0)


@dataclass
class OfdAuditResult:
    page_count: int
    page_sizes_pt: dict[int, tuple[float, float]] = field(default_factory=dict)
    has_signatures: bool = False
    signature_count: int = 0
    missing_fonts: list[str] = field(default_factory=list)
    page_gaps: dict[int, list[dict[str, Any]]] = field(default_factory=dict)
    document_gaps: list[dict[str, Any]] = field(default_factory=list)

    @property
    def gaps(self) -> list[dict[str, Any]]:
        combined = list(self.document_gaps)
        for pno in sorted(self.page_gaps):
            combined.extend(self.page_gaps[pno])
        return combined


def _local(tag: str) -> str:
    return etree.QName(tag).localname if isinstance(tag, str) and tag.startswith("{") else str(tag)


def _find_all_local(elem: etree._Element, name: str) -> list[etree._Element]:
    return [el for el in elem.iter() if _local(el.tag) == name]


def _resolve_zip_path(base_dir: str, rel: str) -> str:
    cleaned = rel.lstrip("/")
    joined = (
        posixpath.normpath(posixpath.join(base_dir, cleaned))
        if base_dir and not rel.startswith("/")
        else posixpath.normpath(cleaned)
    )
    if joined.startswith(("..", "/")):
        raise ValueError(f"Unsafe OFD internal path: {rel!r}")
    return joined


def _safe_parse_xml(raw: bytes) -> etree._Element:
    parser = etree.XMLParser(resolve_entities=False, no_network=True, huge_tree=False)
    return etree.fromstring(raw, parser=parser)


def _parse_physical_box_pt(elem: etree._Element) -> tuple[float, float] | None:
    boxes = _find_all_local(elem, "PhysicalBox")
    if not boxes or not (boxes[0].text or "").strip():
        return None
    parts = (boxes[0].text or "").strip().split()
    if len(parts) != 4:
        return None
    try:
        w_mm, h_mm = float(parts[2]), float(parts[3])
    except ValueError:
        return None
    if w_mm > 0 and h_mm > 0:
        return round(w_mm * _MM_TO_PT, 2), round(h_mm * _MM_TO_PT, 2)
    return None


def inspect_ofd_audit(
    path: Path | str, *, max_unpacked_bytes: int = 512 * 1024 * 1024
) -> OfdAuditResult:
    """Audit OFD container integrity, signatures, embedded fonts, and image objects (§3.1 & §7.2)."""
    file_path = Path(path)
    result = OfdAuditResult(page_count=0)

    try:
        with zipfile.ZipFile(file_path, "r") as zf:
            total_unpacked = sum(info.file_size for info in zf.infolist())
            if total_unpacked > max_unpacked_bytes:
                result.document_gaps.append({"page": None, "reason": "OFD_UNPACKED_SIZE_EXCEEDS_QUOTA"})
                return result
            names = set(zf.namelist())
            if "OFD.xml" not in names:
                result.document_gaps.append({"page": None, "reason": "OFD_MANIFEST_MISSING"})
                return result

            ofd_root = _safe_parse_xml(zf.read("OFD.xml"))
            doc_roots = _find_all_local(ofd_root, "DocRoot")
            if not doc_roots or not (doc_roots[0].text or "").strip():
                result.document_gaps.append({"page": None, "reason": "OFD_DOCROOT_MISSING"})
                return result

            doc_xml_path = _resolve_zip_path("", (doc_roots[0].text or "").strip())
            doc_base_dir = posixpath.dirname(doc_xml_path)

            # Check digital signatures manifest (§3.1: cannot verify cryptographic seal validity statically)
            for se in _find_all_local(ofd_root, "Signatures"):
                sig_rel = (se.text or "").strip()
                if not sig_rel:
                    continue
                sig_path = _resolve_zip_path("", sig_rel)
                if sig_path in names:
                    result.has_signatures = True
                    sig_root = _safe_parse_xml(zf.read(sig_path))
                    sigs = _find_all_local(sig_root, "Signature")
                    result.signature_count += max(len(sigs), 1)
            if result.has_signatures:
                result.document_gaps.append(
                    {
                        "page": None,
                        "reason": f"OFD_SIGNATURE_VALIDITY_NOT_VERIFIED(count={result.signature_count})",
                    }
                )

            if doc_xml_path not in names:
                result.document_gaps.append({"page": None, "reason": f"OFD_DOCUMENT_XML_MISSING:{doc_xml_path}"})
                return result

            doc_xml = _safe_parse_xml(zf.read(doc_xml_path))
            default_size = _parse_physical_box_pt(doc_xml) or _DEFAULT_PAGE_SIZE_PT

            # Inspect PublicRes.xml / DocumentRes.xml for fonts (§3.1 & A10)
            fonts_by_id: dict[str, dict[str, Any]] = {}
            for res_tag in ("PublicRes", "DocumentRes"):
                for rel_el in _find_all_local(doc_xml, res_tag):
                    res_rel = (rel_el.text or "").strip()
                    if not res_rel:
                        continue
                    res_path = _resolve_zip_path(doc_base_dir, res_rel)
                    if res_path not in names:
                        continue
                    res_xml = _safe_parse_xml(zf.read(res_path))
                    res_base = posixpath.dirname(res_path)
                    res_base_loc = res_xml.get("BaseLoc") or ""
                    for f_el in _find_all_local(res_xml, "Font"):
                        fid = str(f_el.get("ID") or "")
                        fname = str(f_el.get("FontName") or f_el.get("FamilyName") or fid)
                        ff_elems = _find_all_local(f_el, "FontFile")
                        font_file_ok = False
                        font_file_declared = False
                        if ff_elems and (ff_elems[0].text or "").strip():
                            font_file_declared = True
                            ff_rel = (ff_elems[0].text or "").strip()
                            cand1 = _resolve_zip_path(posixpath.join(res_base, res_base_loc), ff_rel)
                            cand2 = _resolve_zip_path(res_base, ff_rel)
                            font_file_ok = cand1 in names or cand2 in names
                        fonts_by_id[fid] = {
                            "name": fname,
                            "embedded_ok": font_file_ok,
                            "font_file_declared": font_file_declared,
                            "is_common": fname.strip().lower() in _COMMON_SYSTEM_FONTS,
                        }

            page_elems = _find_all_local(doc_xml, "Page")
            result.page_count = len(page_elems)
            for p_idx, pel in enumerate(page_elems, start=1):
                base_loc = (pel.get("BaseLoc") or "").strip()
                pg_gaps: list[dict[str, Any]] = []
                if not base_loc:
                    pg_gaps.append({"page": p_idx, "reason": "OFD_PAGE_LOC_MISSING"})
                    result.page_gaps[p_idx] = pg_gaps
                    continue
                page_path = _resolve_zip_path(doc_base_dir, base_loc)
                if page_path not in names:
                    pg_gaps.append({"page": p_idx, "reason": f"OFD_PAGE_XML_MISSING:{page_path}"})
                    result.page_gaps[p_idx] = pg_gaps
                    continue

                page_xml = _safe_parse_xml(zf.read(page_path))
                result.page_sizes_pt[p_idx] = _parse_physical_box_pt(page_xml) or default_size

                used_fonts: list[str] = []
                for tobj in _find_all_local(page_xml, "TextObject"):
                    fid = str(tobj.get("Font") or "")
                    if fid and fid not in used_fonts:
                        used_fonts.append(fid)

                for fid in used_fonts:
                    finfo = fonts_by_id.get(fid)
                    if finfo is None:
                        tag = f"font_id:{fid}"
                        if tag not in result.missing_fonts:
                            result.missing_fonts.append(tag)
                        pg_gaps.append({"page": p_idx, "reason": f"OFD_MISSING_FONT_NEEDS_REVIEW:{tag}"})
                    elif not finfo["embedded_ok"] and (finfo["font_file_declared"] or not finfo["is_common"]):
                        fname = str(finfo["name"])
                        if fname not in result.missing_fonts:
                            result.missing_fonts.append(fname)
                        pg_gaps.append({"page": p_idx, "reason": f"OFD_MISSING_FONT_NEEDS_REVIEW:{fname}"})

                img_objs = _find_all_local(page_xml, "ImageObject")
                if img_objs:
                    pg_gaps.append(
                        {
                            "page": p_idx,
                            "reason": f"OFD_IMAGE_OBJECTS_REQUIRE_VISUAL_REVIEW(count={len(img_objs)})",
                        }
                    )
                if pg_gaps:
                    result.page_gaps[p_idx] = pg_gaps
    except (zipfile.BadZipFile, etree.XMLSyntaxError, ValueError, OSError) as exc:
        result.document_gaps.append({"page": None, "reason": f"OFD_PARSE_ERROR:{type(exc).__name__}"})

    return result
