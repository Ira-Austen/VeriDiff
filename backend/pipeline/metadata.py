"""Domain-agnostic document metadata extraction and cross-document provenance analysis."""

from __future__ import annotations

import contextlib
import re
import xml.etree.ElementTree as ET
import zipfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pypdfium2 as pdfium
from PIL import Image

_MAX_XML_BYTES = 512 * 1024
_PDF_DATE_RE = re.compile(
    r"^D:(\d{4})(\d{2})?(\d{2})?(\d{2})?(\d{2})?(\d{2})?"
)
_ISO_DATE_RE = re.compile(
    r"^(\d{4})-(\d{2})-(\d{2})[T ](\d{2}):(\d{2}):(\d{2})"
)
_EXIF_DATE_RE = re.compile(
    r"^(\d{4}):(\d{2}):(\d{2}) (\d{2}):(\d{2}):(\d{2})"
)
_RSID_HEX_RE = re.compile(r"^[0-9A-Fa-f]{8}$")
# 00000000 为空占位；00B47730 为 python-docx 内置空白模板的固定默认 rsidRoot
_IGNORED_DEFAULT_RSIDS = frozenset({"00000000", "00B47730"})

_IGNORED_ACTOR_VALUES = frozenset(
    {
        "",
        "unknown",
        "anonymous",
        "none",
        "null",
        "n/a",
        "wps",
        "wps office",
        "microsoft",
        "microsoft office",
        "office",
        "libreoffice",
        "adobe",
    }
)
_LOW_CONFIDENCE_ACTORS = frozenset(
    {
        "administrator",
        "admin",
        "user",
        "owner",
        "default",
        "pc",
        "lenovo",
        "hp",
        "dell",
        "asus",
        "acer",
        "huawei",
        "xiaomi",
        "apple",
        "mac",
        "macbook",
        "windows",
        "uos",
        "kylin",
        "author",
        "test",
        "root",
        "system",
        "用户",
        "管理员",
        "默认用户",
        "电脑",
    }
)
_IGNORED_TEMPLATES = frozenset(
    {
        "",
        "normal",
        "normal.dot",
        "normal.dotm",
        "normal.dotx",
        "normalemail.dotm",
        "blank",
    }
)
_OOXML_FORMATS = frozenset({"docx", "xlsx", "pptx"})
_IMAGE_FORMATS = frozenset({"jpg", "jpeg", "png", "webp", "tif", "tiff", "bmp", "image"})


@dataclass(frozen=True)
class DocumentMetadataRecord:
    input_id: str
    role: str
    detected_format: str
    metadata: dict[str, str]


def _clean_text(value: Any) -> str:
    if value is None:
        return ""
    s = str(value).strip()
    # Collapse internal whitespace/control characters cleanly
    s = re.sub(r"[\x00-\x1f\x7f]+", " ", s).strip()
    return s


def _normalize_timestamp(raw: Any) -> str:
    s = _clean_text(raw)
    if not s:
        return ""
    m = _PDF_DATE_RE.match(s)
    if m:
        year = m.group(1)
        mo = m.group(2) or "01"
        day = m.group(3) or "01"
        hh = m.group(4) or "00"
        mm = m.group(5) or "00"
        ss = m.group(6) or "00"
        return f"{year}-{mo}-{day} {hh}:{mm}:{ss}"
    m = _ISO_DATE_RE.match(s)
    if m:
        return f"{m.group(1)}-{m.group(2)}-{m.group(3)} {m.group(4)}:{m.group(5)}:{m.group(6)}"
    m = _EXIF_DATE_RE.match(s)
    if m:
        return f"{m.group(1)}-{m.group(2)}-{m.group(3)} {m.group(4)}:{m.group(5)}:{m.group(6)}"
    return s


def _read_zip_xml(zf: zipfile.ZipFile, member: str) -> ET.Element | None:
    try:
        info = zf.getinfo(member)
    except KeyError:
        return None
    if info.file_size <= 0 or info.file_size > _MAX_XML_BYTES:
        return None
    try:
        raw = zf.read(info)
        return ET.fromstring(raw)
    except (zipfile.BadZipFile, OSError, ET.ParseError, ValueError):
        return None


def _extract_ooxml_metadata(file_path: Path, fmt: str) -> dict[str, str]:
    out: dict[str, str] = {}
    try:
        with zipfile.ZipFile(file_path, "r") as zf:
            core = _read_zip_xml(zf, "docProps/core.xml")
            if core is not None:
                for elem in core.iter():
                    tag = elem.tag.rsplit("}", 1)[-1]
                    text = _clean_text(elem.text)
                    if not text:
                        continue
                    if tag == "creator":
                        out["author"] = text
                    elif tag == "lastModifiedBy":
                        out["last_modified_by"] = text
                    elif tag == "title":
                        out["title"] = text
                    elif tag == "created":
                        out["created_at"] = _normalize_timestamp(text)
                    elif tag == "modified":
                        out["modified_at"] = _normalize_timestamp(text)

            app = _read_zip_xml(zf, "docProps/app.xml")
            if app is not None:
                app_name = ""
                app_ver = ""
                for elem in app.iter():
                    tag = elem.tag.rsplit("}", 1)[-1]
                    text = _clean_text(elem.text)
                    if not text:
                        continue
                    if tag == "Company":
                        out["company"] = text
                    elif tag == "Application":
                        app_name = text
                    elif tag == "AppVersion":
                        app_ver = text
                    elif tag == "Template" and text.lower() not in _IGNORED_TEMPLATES:
                        out["template"] = text
                if app_name:
                    out["creator_tool"] = f"{app_name} {app_ver}".strip() if app_ver else app_name

            if fmt == "docx":
                settings = _read_zip_xml(zf, "word/settings.xml")
                if settings is not None:
                    for elem in settings.iter():
                        if elem.tag.rsplit("}", 1)[-1] == "rsidRoot":
                            for attr_k, attr_v in elem.attrib.items():
                                if attr_k.rsplit("}", 1)[-1] == "val":
                                    val = _clean_text(attr_v).upper()
                                    if _RSID_HEX_RE.match(val) and val not in _IGNORED_DEFAULT_RSIDS:
                                        out["docx_rsid_root"] = val
                                    break
                            break
    except (zipfile.BadZipFile, OSError, ValueError):
        return {}
    return out


def _extract_pdf_metadata(file_path: Path) -> dict[str, str]:
    out: dict[str, str] = {}
    doc = None
    try:
        doc = pdfium.PdfDocument(str(file_path))
        meta = doc.get_metadata_dict(skip_empty=True)
    except Exception:  # noqa: BLE001 - 损坏 PDF 的元信息提取不应阻断主流程
        return {}
    finally:
        if doc is not None:
            with contextlib.suppress(Exception):
                doc.close()

    author = _clean_text(meta.get("Author"))
    if author:
        out["author"] = author
    title = _clean_text(meta.get("Title"))
    if title:
        out["title"] = title
    creator = _clean_text(meta.get("Creator"))
    if creator:
        out["creator_tool"] = creator
    producer = _clean_text(meta.get("Producer"))
    if producer:
        out["producer"] = producer
    created = _normalize_timestamp(meta.get("CreationDate"))
    if created:
        out["created_at"] = created
    modified = _normalize_timestamp(meta.get("ModDate"))
    if modified:
        out["modified_at"] = modified
    return out


def _extract_image_metadata(file_path: Path) -> dict[str, str]:
    out: dict[str, str] = {}
    try:
        with Image.open(file_path) as im:
            exif = im.getexif()
            if exif:
                make = _clean_text(exif.get(271))
                model = _clean_text(exif.get(272))
                device = " ".join(p for p in (make, model) if p).strip()
                if device:
                    out["camera_device"] = device
                software = _clean_text(exif.get(305))
                if software:
                    out["creator_tool"] = software
                artist = _clean_text(exif.get(315))
                if artist:
                    out["author"] = artist
                dt_orig = _normalize_timestamp(exif.get(36867) or exif.get(306))
                if dt_orig:
                    out["created_at"] = dt_orig

            info = getattr(im, "info", {}) or {}
            if "author" not in out:
                png_author = _clean_text(info.get("Author") or info.get("author"))
                if png_author:
                    out["author"] = png_author
            if "creator_tool" not in out:
                png_sw = _clean_text(info.get("Software") or info.get("software"))
                if png_sw:
                    out["creator_tool"] = png_sw
            if "created_at" not in out:
                png_time = _normalize_timestamp(info.get("Creation Time"))
                if png_time:
                    out["created_at"] = png_time
    except (OSError, ValueError):
        return {}
    return out


def extract_document_metadata(file_path: Path, detected_format: str) -> dict[str, str]:
    """Extract normalized provenance metadata from PDF, OOXML, or image files without external deps."""
    fmt = (detected_format or "").lower()
    if fmt == "pdf":
        return _extract_pdf_metadata(file_path)
    if fmt in _OOXML_FORMATS:
        return _extract_ooxml_metadata(file_path, fmt)
    if fmt in _IMAGE_FORMATS:
        return _extract_image_metadata(file_path)
    return {}


def _is_meaningful_actor(val: str) -> tuple[bool, str]:
    low = val.strip().lower()
    if not low or low in _IGNORED_ACTOR_VALUES or len(low) < 2:
        return False, "low"
    if low in _LOW_CONFIDENCE_ACTORS:
        return True, "low"
    return True, "high"


def analyze_metadata_clues(
    records: list[DocumentMetadataRecord],
    *,
    compare_mode: str,
) -> list[dict[str, Any]]:
    """Aggregate factual cross-document provenance clues in similarity / batch comparison modes."""
    if compare_mode in ("pair_diff", "folder_pair_diff"):
        return []

    if compare_mode == "all_to_all":
        scope = [r for r in records if r.role == "target"]
    else:
        scope = [r for r in records if r.role in ("reference", "target")]

    if len(scope) < 2:
        return []

    clues: list[dict[str, Any]] = []

    def _collect(
        *,
        field_name: str,
        clue_type: str,
        label: str,
        default_confidence: str,
        explanation_tpl: str,
        normalize_key_lower: bool = True,
        actor_filter: bool = False,
        min_len: int = 2,
    ) -> None:
        buckets: dict[str, tuple[str, list[str]]] = {}
        for rec in scope:
            raw_val = (rec.metadata or {}).get(field_name, "").strip()
            if len(raw_val) < min_len:
                continue
            conf = default_confidence
            if actor_filter:
                ok, actor_conf = _is_meaningful_actor(raw_val)
                if not ok:
                    continue
                conf = actor_conf
            key = raw_val.lower() if normalize_key_lower else raw_val
            if key not in buckets:
                buckets[key] = (raw_val, [rec.input_id])
            elif rec.input_id not in buckets[key][1]:
                buckets[key][1].append(rec.input_id)

        for key in sorted(buckets.keys()):
            display_val, doc_ids = buckets[key]
            if len(doc_ids) < 2:
                continue
            if compare_mode == "one_to_many":
                roles = {r.role for r in scope if r.input_id in doc_ids}
                if "target" not in roles:
                    continue
            conf = default_confidence
            if actor_filter:
                _, conf = _is_meaningful_actor(display_val)
            clues.append(
                {
                    "clue_type": clue_type,
                    "label": label,
                    "field": field_name,
                    "value": display_val,
                    "confidence": conf,
                    "doc_ids": doc_ids,
                    "count": len(doc_ids),
                    "explanation": explanation_tpl.format(count=len(doc_ids)),
                }
            )

    _collect(
        field_name="docx_rsid_root",
        clue_type="SHARED_DOCX_RSID_ROOT",
        label="相同源文件编辑标识 (rsidRoot)",
        default_confidence="high",
        explanation_tpl="{count} 份 DOCX 文档共享相同的底层修订根标识，可能由同一母本复制修改生成。",
        normalize_key_lower=False,
        min_len=8,
    )
    _collect(
        field_name="author",
        clue_type="SHARED_AUTHOR",
        label="相同文档作者",
        default_confidence="high",
        explanation_tpl="{count} 份文档的作者属性一致，建议结合正文与文件来源核实。",
        actor_filter=True,
    )
    _collect(
        field_name="last_modified_by",
        clue_type="SHARED_LAST_MODIFIED_BY",
        label="相同末次修改人",
        default_confidence="high",
        explanation_tpl="{count} 份文档的最后修改人属性一致，建议结合编辑历史核实。",
        actor_filter=True,
    )
    _collect(
        field_name="company",
        clue_type="SHARED_COMPANY",
        label="相同单位/组织属性",
        default_confidence="medium",
        explanation_tpl="{count} 份文档的单位/组织元数据一致。",
        actor_filter=True,
    )
    _collect(
        field_name="template",
        clue_type="SHARED_TEMPLATE_FILE",
        label="相同自定义文档模板",
        default_confidence="medium",
        explanation_tpl="{count} 份文档引用了相同的非默认模板名称。",
    )
    _collect(
        field_name="created_at",
        clue_type="SHARED_CREATION_TIMESTAMP",
        label="相同创建时间（精确到秒）",
        default_confidence="high",
        explanation_tpl="{count} 份文档的创建时间戳精确一致，可能源自同一母本或批量导出。",
        normalize_key_lower=False,
        min_len=19,
    )
    _collect(
        field_name="modified_at",
        clue_type="SHARED_MODIFIED_TIMESTAMP",
        label="相同修改时间（精确到秒）",
        default_confidence="medium",
        explanation_tpl="{count} 份文档的最后修改时间戳精确一致。",
        normalize_key_lower=False,
        min_len=19,
    )
    _collect(
        field_name="camera_device",
        clue_type="SHARED_CAPTURE_DEVICE",
        label="相同采集设备型号",
        default_confidence="medium",
        explanation_tpl="{count} 份图像文件记录了相同的拍摄/扫描设备型号。",
    )

    conf_rank = {"high": 0, "medium": 1, "low": 2}
    clues.sort(key=lambda c: (conf_rank.get(str(c["confidence"]), 9), -int(c["count"]), str(c["clue_type"])))
    return clues
