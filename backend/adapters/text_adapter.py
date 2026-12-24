"""TXT, Markdown, and CSV text adapter with encoding confirmation, newline preservation, and UTF-16 mapping (§3.1)."""

from __future__ import annotations

import csv
import io
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from backend.pipeline.geometry import Utf16Index

TEXT_ADAPTER_VERSION = "text_adapter_v2.0"
SUPPORTED_TEXT_EXTENSIONS = {".txt", ".md", ".markdown", ".csv"}


@dataclass
class TextLineUnit:
    line_index: int  # 1-based
    text: str  # raw line without trailing line break
    line_ending: str  # "\r\n" | "\n" | "\r" | ""
    char_start: int  # 0-based in full_text
    char_end: int
    utf16_start: int
    utf16_end: int


@dataclass
class CsvRecordUnit:
    record_index: int  # 1-based
    fields: list[str]


@dataclass
class TextDocumentResult:
    format_name: str  # "txt" | "md" | "csv"
    encoding: str
    encoding_ambiguous: bool
    full_text: str
    lines: list[TextLineUnit]
    csv_records: list[CsvRecordUnit] = field(default_factory=list)
    gaps: list[dict[str, Any]] = field(default_factory=list)


def detect_and_decode_bytes(
    raw: bytes, *, explicit_encoding: str | None = None
) -> tuple[str, str, bool]:
    """Decode bytes with UTF-8/BOM or GB18030 detection; flags ambiguity rather than guessing silently."""
    if explicit_encoding:
        return raw.decode(explicit_encoding), explicit_encoding, False

    if raw.startswith(b"\xef\xbb\xbf"):
        return raw.decode("utf-8-sig"), "utf-8-sig", False
    if raw.startswith((b"\xff\xfe", b"\xfe\xff")):
        return raw.decode("utf-16"), "utf-16", False

    try:
        return raw.decode("utf-8"), "utf-8", False
    except UnicodeDecodeError:
        pass

    try:
        return raw.decode("gb18030"), "gb18030", False
    except UnicodeDecodeError:
        # Fallback with replacement char AND mark encoding_ambiguous=True so downstream flags NEEDS_REVIEW
        return raw.decode("utf-8", errors="replace"), "utf-8-lossy", True


def load_text_document(
    path: Path | str,
    *,
    explicit_encoding: str | None = None,
    format_hint: str | None = None,
) -> TextDocumentResult:
    """Parse TXT, MD, or CSV preserving original line endings, 1-based line ranges, and CSV quoting."""
    file_path = Path(path)
    ext = file_path.suffix.lower()
    hint = (format_hint or "").lower()
    if hint in ("csv", "md", "markdown", "txt"):
        fmt = "md" if hint == "markdown" else hint
    else:
        fmt = "csv" if ext == ".csv" else ("md" if ext in (".md", ".markdown") else "txt")
    raw = file_path.read_bytes()
    text, encoding, ambiguous = detect_and_decode_bytes(raw, explicit_encoding=explicit_encoding)

    gaps: list[dict[str, Any]] = []
    if ambiguous:
        gaps.append({"reason": "ENCODING_AMBIGUOUS_NEEDS_CONFIRMATION", "detected": encoding})

    lines: list[TextLineUnit] = []
    utf16 = Utf16Index(text)
    cursor = 0
    for idx, raw_line in enumerate(text.splitlines(keepends=True), start=1):
        if raw_line.endswith("\r\n"):
            body, ending = raw_line[:-2], "\r\n"
        elif raw_line.endswith("\n"):
            body, ending = raw_line[:-1], "\n"
        elif raw_line.endswith("\r"):
            body, ending = raw_line[:-1], "\r"
        else:
            body, ending = raw_line, ""
        start = cursor
        end = start + len(body)
        u16_s, u16_e = utf16.span(start, end)
        lines.append(
            TextLineUnit(
                line_index=idx,
                text=body,
                line_ending=ending,
                char_start=start,
                char_end=end,
                utf16_start=u16_s,
                utf16_end=u16_e,
            )
        )
        cursor += len(raw_line)

    csv_records: list[CsvRecordUnit] = []
    if fmt == "csv":
        try:
            reader = csv.reader(io.StringIO(text, newline=""))
            for r_idx, row in enumerate(reader, start=1):
                csv_records.append(CsvRecordUnit(record_index=r_idx, fields=row))
        except csv.Error as exc:
            gaps.append({"reason": f"CSV_PARSE_ERROR:{exc}"})

    return TextDocumentResult(
        format_name=fmt,
        encoding=encoding,
        encoding_ambiguous=ambiguous,
        full_text=text,
        lines=lines,
        csv_records=csv_records,
        gaps=gaps,
    )
