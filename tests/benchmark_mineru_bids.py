"""本机逐份运行两档 MinerU，按文件与档位断点续跑。只在 runtime 保存检查点。"""

from __future__ import annotations

import argparse
import hashlib
import json
import threading
import time
from collections import Counter
from contextlib import contextmanager
from pathlib import Path

from backend.adapters import mineru_adapter as mineru
from backend.adapters.pdf_adapter import PdfAdapter
from backend.pipeline.fields import CriticalField
from backend.pipeline.table_fields import fields_in_block

PAGE_COUNTS = (288, 387, 282, 95, 149, 87, 89, 90, 96, 96)
OUTPUT = mineru.RUNTIME / "mineru-benchmark"


def _digest(path: Path) -> str:
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def _save(path: Path, data: dict | list) -> None:
    temp = path.with_suffix(".tmp")
    temp.write_text(json.dumps(data, ensure_ascii=False, allow_nan=False), encoding="utf-8")
    temp.replace(path)


@contextmanager
def _measure():
    import psutil

    process = psutil.Process()
    stop = threading.Event()
    stats = {"peak_rss_bytes": 0, "samples": 0, "denied": 0, "tree_samples": 0}
    errors = []

    def sample():
        while not stop.is_set():
            try:
                rss = process.memory_info().rss
                children = process.children(recursive=True)
                for child in children:
                    try:
                        rss += child.memory_info().rss
                    except psutil.NoSuchProcess:
                        continue
                stats["peak_rss_bytes"] = max(stats["peak_rss_bytes"], rss)
                stats["samples"] += 1
                stats["tree_samples"] += bool(children)
            except psutil.AccessDenied:
                stats["denied"] += 1
            except (psutil.Error, OSError) as exc:
                errors.append(exc)
                return
            stop.wait(0.5)

    thread = threading.Thread(target=sample, daemon=True)
    start = time.monotonic()
    thread.start()
    try:
        yield stats
    finally:
        stop.set()
        thread.join()
        stats["seconds"] = round(time.monotonic() - start, 3)
    if errors:
        raise RuntimeError("进程树采样中断") from errors[0]
    if not stats["tree_samples"] or stats["denied"]:
        raise RuntimeError("进程树内存采样不完整")


def _source_index(units: list[dict], regions: list) -> dict:
    """从原始物理区块建立索引，避免仅用生成字段的正文自证定位正确。"""
    blocks = {}
    for unit in units:
        for block in unit["blocks"]:
            path = ".".join(map(str, [block["index"], *block["path"]]))
            key = unit["page"], f"mineru/{block['type']}/{path}"
            if key in blocks:
                raise ValueError("原页区块路径重复")
            blocks[key] = block
    sources = {}
    for page, lo, hi, region in regions:
        key = page, region["logical_path"]
        if key not in blocks or key in sources:
            raise ValueError("正文区块缺少唯一的原页来源")
        sources[key] = lo, hi, blocks[key]
    return sources


def _matches_source(anchor: dict, item: CriticalField, sources: dict, uncertain: set[int]) -> bool:
    path, _, cell = anchor["logical_path"].partition("/cell/")
    source = sources.get((anchor["unit_index"], path))
    if source is None:
        return False
    lo, hi, block = source
    start, end = anchor["char_start"], anchor["char_end"]
    if not (lo <= start < end <= hi and item.char_start <= start < end <= item.char_end):
        return False
    raw = block["text"]
    offset = len(raw) - len(raw.lstrip()) - lo
    a, b = start + offset, end + offset
    if raw[a:b] != item.raw_text[start - item.char_start : end - item.char_start]:
        return False
    if not cell:
        # 续接待核时可能只发布区域。原始网格存在也不应强制填入行列。
        return not block.get("table_cells") or anchor["unit_index"] in uncertain
    cells = [c for c in block.get("table_cells", ()) if c["start"] <= a < b <= c["end"]]
    if len(cells) != 1:
        return False
    c = cells[0]
    expected = f"{c['row']}/{c['column']}/{c['rowspan']}/{c['colspan']}"
    if "logical_row" in c:
        expected += f"/logical/{c['logical_row']}/{c['logical_column']}/{c['logical_colspan']}"
    return cell == expected


def _summarize(units: list[dict], pdf: PdfAdapter) -> dict:
    pages = []
    review_keys = {}
    for unit in units:
        number, blocks = unit["page"], unit["blocks"]
        report, pixels = pdf.inspect_for_mineru(number)
        if report.annotation_review_keys:
            review_keys[number] = report.annotation_review_keys
        unit.update(display_width=report.display_width, display_height=report.display_height)
        gaps = mineru.coverage_gaps(blocks, pixels, report)
        pages.append(
            {
                "page": number,
                "gaps": gaps,
                "annotation_pixels_changed": report.annotation_pixels_changed,
                "annotations": Counter(a.kind for a in report.annotations),
                "annotations_without_box": sum(a.bbox is None for a in report.annotations),
                "native_chars": len("".join(report.native_text.split())),
                "chars": len("".join(mineru.physical_text(unit).split())),
                "blocks": Counter(b["type"] for b in blocks),
                "ocr_lines": sum(len(b.get("ocr_lines", [])) for b in blocks),
                "tables_joined": sum("table_prev" in b for b in blocks),
                "cells": sum(len(b.get("table_cells", ())) for b in blocks),
                "paragraphs_joined": sum(
                    "join" in b and b["join"]["prev"][0] != number for b in blocks
                ),
            }
        )
    doc, uncertain = mineru.build_document(units, separate_hf=True, is_pdf=True)
    groups = mineru.annotation_review_groups(review_keys)
    for page in pages:
        page.update(groups.get(page["page"], {}))
        if page["page"] in uncertain:
            page["gaps"].append("MINERU_CONTINUATION_REVIEW")
    sources = _source_index(units, doc.regions)
    fields = Counter()
    missing = wrong_text = located_cells = logical_cells = 0
    for text, start, _, _ in doc.paragraphs:
        for item in fields_in_block(text, start, doc.tables.get(start)):
            fields[item.field_type] += 1
            anchors = doc.anchors("A", "sample", item.char_start, item.char_end)
            if not all(_matches_source(a, item, sources, uncertain) for a in anchors):
                raise ValueError("字段的原页区块、文字区间或单元格坐标不一致")
            wrong_text += doc.body_text[item.char_start : item.char_end] != item.raw_text
            located_cells += any("/cell/" in a.get("logical_path", "") for a in anchors)
            logical_cells += any("/logical/" in a.get("logical_path", "") for a in anchors)
            if not anchors or any(not a.get("polygon") for a in anchors):
                missing += 1
    return {
        "checked": sum(not p["gaps"] for p in pages),
        "empty": [p["page"] for p in pages if not p["chars"]],
        "gaps": Counter(g for p in pages for g in p["gaps"]),
        "fields": fields,
        "fields_without_region": missing,
        "fields_wrong_text": wrong_text,
        "fields_in_cells": located_cells,
        "fields_in_continued_tables": logical_cells,
        "pages": pages,
    }


def _run(path: Path, tier: str, key: dict, keep_records: bool) -> dict:
    name = f"{key['sample']}-{tier}"
    folder = OUTPUT / key["runtime"]["worker_sha256"][:16]
    folder.mkdir(parents=True, exist_ok=True)
    target = folder / f"{name}.json"
    raw = folder / f"{name}.records.json"
    if target.exists():
        try:
            saved = json.loads(target.read_text(encoding="utf-8"))
        except ValueError:
            saved = {}
        if _valid(saved, key, raw if keep_records else None):
            return saved
    print("开始", name, key["count"], flush=True)
    with PdfAdapter(path) as pdf:
        pages = list(range(1, pdf.page_count + 1))
        with _measure() as metrics:
            units = mineru.parse_document(
                pdf=path,
                frames={},
                pages=pages,
                tier=tier,
                directory=folder,
                check_active=lambda: None,
            ).pages
        start = time.monotonic()
        summary = _summarize(units, pdf)
        summary["check_seconds"] = round(time.monotonic() - start, 3)
    if _digest(path) != key["pdf_sha256"] or mineru.verify_runtime() != key["runtime"]:
        raise RuntimeError("样本或解析环境发生变化")
    if keep_records:
        _save(raw, units)
        summary["records_sha256"] = _digest(raw)
    result = {"key": key, **metrics, **summary}
    result["checksum"] = _checksum(result)
    _save(target, result)
    return result


def _checksum(data: dict) -> str:
    body = json.dumps(data, sort_keys=True, ensure_ascii=False, allow_nan=False)
    return hashlib.sha256(body.encode("utf-8")).hexdigest()


def _valid(saved: dict, key: dict, raw: Path | None) -> bool:
    if not isinstance(saved, dict) or saved.get("key") != key:
        return False
    data = saved.copy()
    if data.pop("checksum", None) != _checksum(data):
        return False
    if [p["page"] for p in data["pages"]] != list(range(1, key["count"] + 1)):
        return False
    return raw is None or (raw.is_file() and saved.get("records_sha256") == _digest(raw))


def _compare_visibility(saved: dict, summary: dict) -> dict:
    """仅允许 PDF 可见性规则变化，逐页验证其余统计与字段检查完全一致。"""

    def other_stats(page):
        stats = dict(page, gaps=[g for g in page["gaps"] if not g.startswith("MINERU_PDF_")])
        for field in (
            "annotation_pixels_changed",
            "annotations",
            "annotations_without_box",
            "annotation_layout_page",
            "annotation_match_page",
        ):
            stats.pop(field, None)
        return stats

    changes = []
    for before, after in zip(saved["pages"], summary["pages"], strict=True):
        if other_stats(before) != other_stats(after):
            raise ValueError(f"第 {before['page']} 页非可见性统计变化")
        if bool(before["gaps"]) != bool(after["gaps"]):
            changes.append(after["page"])
    for key, value in summary.items():
        if key not in {"pages", "checked", "gaps"} and saved.get(key) != value:
            raise ValueError(f"非可见性统计变化 {key}")
    return {
        **summary,
        "seconds": saved["seconds"],
        "peak_rss_bytes": saved["peak_rss_bytes"],
        "previous_checked": saved["checked"],
        "coverage_changed_pages": changes,
    }


def _recheck(
    path: Path, key: dict, *, compare_visibility: bool = False, compare_fields: bool = False
) -> dict:
    """用当前检查逻辑复验同版解析结果，保留原基准与计时。"""
    name = f"{key['sample']}-{key['tier']}"
    folder = OUTPUT / key["runtime"]["worker_sha256"][:16]
    raw = folder / f"{name}.records.json"
    target = folder / f"{name}.json"
    if not target.is_file() or not raw.is_file():
        raise ValueError(f"{name} 缺少基准或原始区块，请先带 --keep-records 运行基准")
    saved = json.loads(target.read_text(encoding="utf-8"))
    original = saved.get("key", {}) if isinstance(saved, dict) else {}
    if not isinstance(original, dict) or not _valid(
        saved, dict(key, checks=original.get("checks")), raw
    ):
        raise ValueError(f"{name} 输入、解析环境或结果校验失败")
    if compare_fields:
        # 区块文字、页序和定位规则必须不变。脚本本身可新增复核选项。
        before, after = original["checks"], key["checks"]
        fixed = (before.keys() | after.keys()) - {"fields.py", "benchmark_mineru_bids.py"}
        if any(before.get(k) != after.get(k) for k in fixed):
            raise ValueError(f"{name} 字段提取之外的检查代码变化，请重新测量")
    units = json.loads(raw.read_text(encoding="utf-8"))
    if [u["page"] for u in units] != list(range(1, key["count"] + 1)):
        raise ValueError(f"{name} 原始区块页序不符")
    with PdfAdapter(path) as pdf:
        summary = _summarize(units, pdf)
    if compare_visibility:
        return _compare_visibility(saved, summary)
    changed = [k for k, value in summary.items() if saved.get(k) != value]
    if compare_fields:
        allowed = {"fields", "fields_in_cells", "fields_in_continued_tables"}
        if (
            set(changed) - allowed
            or summary["fields_wrong_text"]
            or summary["fields_without_region"]
        ):
            raise ValueError(f"{name} 非字段统计变化或字段定位失败，请核对 {changed}")
        return {
            **summary,
            "previous_fields": saved["fields"],
            "seconds": saved["seconds"],
            "peak_rss_bytes": saved["peak_rss_bytes"],
        }
    if changed:
        raise ValueError(f"{name} 复核统计变化，请重新测量 {changed}")
    return saved


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("root", type=Path)
    options = parser.add_mutually_exclusive_group()
    options.add_argument("--keep-records", action="store_true", help="留存含原文的本地复核数据")
    options.add_argument("--recheck", action="store_true", help="只读复验同一版本的完整基准")
    options.add_argument("--compare-fields", action="store_true", help="只读对照关键字段提取规则")
    options.add_argument(
        "--compare-visibility", action="store_true", help="只读对照新旧 PDF 可见性规则"
    )
    args = parser.parse_args()
    root = args.root.resolve(strict=True)
    files = sorted(root.rglob("*.pdf"), key=lambda p: p.relative_to(root).as_posix().casefold())
    if len(files) != len(PAGE_COUNTS):
        raise ValueError("样本数量不符")
    runtime = mineru.verify_runtime()
    checks = {
        p.name: _digest(p)
        for p in (
            Path(__file__),
            Path(mineru.__file__),
            mineru.WORKER.with_name("fields.py"),
            mineru.WORKER.with_name("table_fields.py"),
            mineru.WORKER.with_name("diff.py"),
            mineru.WORKER.with_name("coverage.py"),
            Path(mineru.__file__).with_name("pdf_adapter.py"),
        )
    }
    keys = []
    for i, (path, count) in enumerate(zip(files, PAGE_COUNTS, strict=True), 1):
        with PdfAdapter(path) as pdf:
            if pdf.page_count != count:
                raise ValueError(f"S{i:02} 页数不符，请核对样本顺序")
        keys.append(
            {
                "sample": f"S{i:02}",
                "count": count,
                "pdf_sha256": _digest(path),
                "runtime": runtime,
                "checks": checks,
            }
        )
    completed = 0
    read_only = args.recheck or args.compare_visibility or args.compare_fields
    if read_only:
        print("只读复验，显示原始推理耗时及内存采样", flush=True)
    failures = []
    totals = {tier: Counter() for tier in ("flash", "basic")}
    for group in ((8, 9), (4,), (5,), (6,), (7,), (3,), (2,), (0,), (1,)):
        for tier in ("flash", "basic"):
            for i in group:
                key = dict(keys[i], tier=tier)
                if mineru.verify_runtime() != runtime:
                    raise RuntimeError("解析环境发生变化，请重新运行")
                try:
                    if read_only:
                        result = _recheck(
                            files[i],
                            key,
                            compare_visibility=args.compare_visibility,
                            compare_fields=args.compare_fields,
                        )
                    else:
                        result = _run(files[i], tier, key, args.keep_records)
                except mineru.MineruParseError:
                    failures.append((key["sample"], tier))
                    print("解析未完成，重跑时将重试", failures[-1], flush=True)
                    continue
                completed += key["count"]
                total = totals[tier]
                if args.compare_fields:
                    before, after = result["previous_fields"], result["fields"]
                    total["previous_fields"] += sum(before.values())
                    for kind in sorted(before.keys() | after.keys()):
                        if before.get(kind, 0) != after.get(kind, 0):
                            print(
                                key["sample"],
                                tier,
                                kind,
                                before.get(kind, 0),
                                "→",
                                after.get(kind, 0),
                            )
                if args.compare_visibility:
                    total["previous_checked"] += result["previous_checked"]
                    total.update(result["gaps"])
                    for field in ("annotation_layout_page", "annotation_match_page"):
                        reps = [p[field] for p in result["pages"] if field in p]
                        total[field + "s"] += len(reps)
                        total[field + "_groups"] += len(set(reps))
                        if reps:
                            print(key["sample"], tier, field, len(reps), "页", len(set(reps)), "组")
                    for page in result["pages"]:
                        if page["annotations"]:
                            changed = page["annotation_pixels_changed"]
                            total[f"annotation_pixels_changed_{changed}"] += 1
                            total["annotations_without_box"] += page["annotations_without_box"]
                            total["annotations"] += sum(page["annotations"].values())
                    if result["coverage_changed_pages"]:
                        print(
                            key["sample"], tier, "覆盖状态变化页", result["coverage_changed_pages"]
                        )
                total.update(
                    {
                        "pages": key["count"],
                        "checked": result["checked"],
                        "empty": len(result["empty"]),
                        "seconds": result["seconds"],
                        "fields_wrong_text": result["fields_wrong_text"],
                        "fields_without_region": result["fields_without_region"],
                        "fields_in_cells": result["fields_in_cells"],
                        "fields": sum(result["fields"].values()),
                        "logical_fields": result["fields_in_continued_tables"],
                        "tables_joined": sum(p["tables_joined"] for p in result["pages"]),
                        "paragraphs_joined": sum(p["paragraphs_joined"] for p in result["pages"]),
                    }
                )
                total["peak_mib"] = max(total["peak_mib"], round(result["peak_rss_bytes"] / 2**20))
                print(
                    key["sample"],
                    tier,
                    result["checked"],
                    "/",
                    key["count"],
                    result["seconds"],
                    "秒",
                    round(result["peak_rss_bytes"] / 2**20),
                    "MiB",
                    result["gaps"],
                    "累计",
                    completed,
                    flush=True,
                )
    for tier, values in totals.items():
        print(tier, dict(values))
    if failures or completed != sum(PAGE_COUNTS) * 2:
        raise SystemExit("部分文档解析失败，请重跑")
    if any(v["fields_wrong_text"] or v["fields_without_region"] for v in totals.values()):
        raise SystemExit("存在无法回读的字段或缺少区域框，需要复核")


if __name__ == "__main__":
    main()
