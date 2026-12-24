"""PPTX adapter using python-pptx: slides, tables, speaker notes, hidden slides, and unparsed object gaps (§3.1 & A10)."""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from pptx import Presentation
from pptx.enum.shapes import MSO_SHAPE_TYPE

PPTX_ADAPTER_VERSION = "pptx_adapter_v1.0"


@dataclass
class PptxSlideUnit:
    slide_index: int  # 1-based
    is_hidden: bool
    texts: list[str]
    table_rows: list[str]
    notes_text: str
    gaps: list[dict[str, Any]] = field(default_factory=list)

    @property
    def combined_text(self) -> str:
        lines: list[str] = [f"[Slide {self.slide_index}{'|HIDDEN' if self.is_hidden else ''}]"]
        lines.extend(self.texts)
        lines.extend(self.table_rows)
        if self.notes_text.strip():
            lines.append(f"[Notes]: {self.notes_text.strip()}")
        return "\n".join(lines)


@dataclass
class PptxDocumentResult:
    slides: list[PptxSlideUnit]
    gaps: list[dict[str, Any]] = field(default_factory=list)

    @property
    def combined_text(self) -> str:
        return "\n".join(s.combined_text for s in self.slides)


def _walk_shapes(
    shapes: Any,
    *,
    slide_index: int,
    prefix: str,
    out_texts: list[str],
    out_tables: list[str],
    out_gaps: list[dict[str, Any]],
) -> None:
    for idx, shape in enumerate(shapes, start=1):
        spath = f"{prefix}/shape[{idx}]"
        stype = shape.shape_type

        if stype == MSO_SHAPE_TYPE.GROUP:
            _walk_shapes(
                shape.shapes,
                slide_index=slide_index,
                prefix=spath,
                out_texts=out_texts,
                out_tables=out_tables,
                out_gaps=out_gaps,
            )
            continue

        if shape.has_text_frame:
            for p in shape.text_frame.paragraphs:
                txt = p.text.strip()
                if txt:
                    out_texts.append(txt)

        if shape.has_table:
            for row in shape.table.rows:
                cells = [c.text.strip().replace("\n", " ") for c in row.cells]
                if any(cells):
                    out_tables.append("\t".join(cells))

        if shape.has_chart:
            out_gaps.append(
                {
                    "slide": slide_index,
                    "logical_path": spath,
                    "reason": "UNPARSED_CHART_OBJECT_NEEDS_REVIEW",
                }
            )
        elif stype in (MSO_SHAPE_TYPE.EMBEDDED_OLE_OBJECT, MSO_SHAPE_TYPE.LINKED_OLE_OBJECT):
            out_gaps.append(
                {
                    "slide": slide_index,
                    "logical_path": spath,
                    "reason": "UNPARSED_EMBEDDED_OBJECT_NEEDS_REVIEW",
                }
            )
        elif stype == MSO_SHAPE_TYPE.PICTURE:
            out_gaps.append(
                {
                    "slide": slide_index,
                    "logical_path": spath,
                    "reason": "SLIDE_EMBEDDED_IMAGE_REQUIRES_VISUAL_OR_OCR_REVIEW",
                }
            )


def extract_pptx_presentation(
    path: Path | str,
    *,
    include_hidden_slides: bool = True,
    include_notes: bool = True,
) -> PptxDocumentResult:
    """Parse PPTX slides, tables, optional notes and hidden slides, surfacing unparsed objects as gaps (§3.1)."""
    prs = Presentation(str(path))
    slides_out: list[PptxSlideUnit] = []
    all_gaps: list[dict[str, Any]] = []

    for s_idx, slide in enumerate(prs.slides, start=1):
        # OOXML <p:sld show="0"> marks a hidden slide
        is_hidden = slide._element.get("show") == "0"
        if is_hidden and not include_hidden_slides:
            continue

        texts: list[str] = []
        tables: list[str] = []
        slide_gaps: list[dict[str, Any]] = []

        if is_hidden:
            slide_gaps.append({"slide": s_idx, "reason": "HIDDEN_SLIDE_INCLUDED"})

        _walk_shapes(
            slide.shapes,
            slide_index=s_idx,
            prefix=f"slide[{s_idx}]",
            out_texts=texts,
            out_tables=tables,
            out_gaps=slide_gaps,
        )

        notes_text = ""
        if include_notes and slide.has_notes_slide and slide.notes_slide.notes_text_frame is not None:
            notes_text = slide.notes_slide.notes_text_frame.text or ""

        slides_out.append(
            PptxSlideUnit(
                slide_index=s_idx,
                is_hidden=is_hidden,
                texts=texts,
                table_rows=tables,
                notes_text=notes_text,
                gaps=slide_gaps,
            )
        )
        all_gaps.extend(slide_gaps)

    return PptxDocumentResult(slides=slides_out, gaps=all_gaps)
