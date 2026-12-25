"""独立 Python 3.11 进程。只接收本地文件，在任务临时目录写出物理来源和逻辑关系。"""

from __future__ import annotations

import json
import re
import sys
from importlib.metadata import version
from pathlib import Path


def _is_stdlib_socketpair(event: str, args: tuple) -> bool:
    """Windows 下 asyncio.ProactorEventLoop 通过标准库 socket._fallback_socketpair 创建进程内自唤醒管道。"""
    if event != "socket.connect" or len(args) < 2:
        return False
    address = args[1]
    if not (isinstance(address, tuple) and address and address[0] in {"127.0.0.1", "::1"}):
        return False
    try:
        frame = sys._getframe(2)
    except ValueError:
        return False
    return (
        frame.f_code.co_name == "_fallback_socketpair"
        and Path(frame.f_code.co_filename).name == "socket.py"
    )


def _offline(event: str, args: tuple) -> None:
    if event in {"socket.connect", "socket.getaddrinfo", "socket.sendto"}:
        if _is_stdlib_socketpair(event, args):
            return
        raise PermissionError("禁止联网解析")


# Windows 的 PDF 渲染子进程还会以 __mp_main__ 加载本文件。
if __name__ in {"__main__", "__mp_main__"}:
    sys.addaudithook(_offline)


def _leaves(block, path=()):
    from docvortex.schema import BlockBase

    content = block.content
    if isinstance(content, list) and content and isinstance(content[0], BlockBase):
        for i, child in enumerate(content):
            yield from _leaves(child, (*path, i))
    else:
        yield block, path


def _table_text(html: str) -> str:
    from docvortex.content.table import build_table_state_from_html

    table = build_table_state_from_html(html)
    if table is None:
        return ""
    return "\n".join(
        "\t".join(cell.get_text() for cell in row.find_all(["td", "th"], recursive=False))
        for row in table.rows
    )


def _table_content(item: dict, content: str) -> str:
    # Flash 的扫描表格也可能直接返回保留空格和换行的 OCR 文字。
    if not re.search(r"<(?:table|thead|tbody|tfoot|tr|t[dh])(?=[\s>/])", content, re.IGNORECASE):
        item["table_grid_review"] = True
        return content
    item["html"] = content
    return _table_text(content)


def _grid(html: str):
    from docvortex.render._internal.common.html_table import HtmlTableError, parse_html_tables

    try:
        grids = parse_html_tables(html)
    except HtmlTableError:
        return None
    if len(grids) != 1 or grids[0].tag.find("table") is not None:
        return None
    return grids[0]


def _index_physical_cells(block: dict):
    """原页独立回读，行列从 1 起算，偏移相对原始块。"""
    grid = _grid(block["html"]) if block.get("html") else None
    if grid is None:
        return None
    cells = []
    lines = [[] for _ in range(grid.row_count)]
    cursor = last_row = 0
    for cell in grid.cells:
        value = cell.tag.get_text()
        cursor += cell.row - last_row + bool(lines[cell.row])
        lines[cell.row].append(value)
        last_row = cell.row
        cells.append(
            {
                "row": cell.row + 1,
                "column": cell.column + 1,
                "rowspan": cell.rowspan,
                "colspan": cell.colspan,
                "start": cursor,
                "end": cursor + len(value),
            }
        )
        cursor += len(value)
    if "\n".join("\t".join(line) for line in lines) != block["text"]:
        return None
    block["table_cells"] = cells
    return grid


def _header_block(grid, count: int):
    """校验前 count 行自封闭、非空且未在同页正文行中重复出现。"""
    if count <= 0 or grid.row_count <= count:
        return None
    rows = [[] for _ in range(grid.row_count)]
    for cell in grid.cells:
        if cell.row < count and cell.end_row >= count:
            return None
        rows[cell.row].append((cell.column, cell.rowspan, cell.colspan, cell.tag.get_text()))
    head = rows[:count]
    if not any(value.strip() for row in head for *_, value in row):
        return None
    for start in range(count, grid.row_count - count + 1):
        if rows[start : start + count] == head:
            return None
    return head


def _docvortex_repeated_header_skips(parts: list[dict], grids: list) -> list[int] | None:
    """直接消费 DocVortex 官方表头检测结果，避免手写重复表头猜测逻辑。"""
    from docvortex.content.table import (
        build_table_state_from_html,
        detect_table_headers,
        expand_header_count_by_rowspan,
    )

    first_state = build_table_state_from_html(parts[0]["html"])
    if first_state is None:
        return None
    skips = [0]
    for block, grid in zip(parts[1:], grids[1:], strict=True):
        curr_state = build_table_state_from_html(block["html"])
        if curr_state is None:
            return None
        header_count, _, _ = detect_table_headers(first_state, curr_state)
        skip = expand_header_count_by_rowspan(curr_state.rows, header_count) if header_count else 0
        if skip:
            expected = _header_block(grids[0], skip)
            if not expected or _header_block(grid, skip) != expected:
                return None
        skips.append(skip)
    return skips


def _map_table_cells(parts: list[dict]) -> bool:
    # 必须先检查每一页，不能因某一页损坏而丢掉其余页的原格。
    grids = [_index_physical_cells(block) for block in parts]
    if any(grid is None for grid in grids):
        return False
    if len(parts) == 1:
        return True
    merged = _grid(parts[0]["logical_html"])
    if merged is None:
        return False
    omitted = sum(grid.row_count for grid in grids) - merged.row_count
    if omitted < 0:
        return False
    if omitted:
        skips = _docvortex_repeated_header_skips(parts, grids)
        if skips is None or sum(skips) != omitted:
            return False
    else:
        skips = [0] * len(parts)

    rows = index = 0
    mapped = []
    for block, grid, skip in zip(parts, grids, skips, strict=True):
        edges = {}
        for cell, entry in zip(grid.cells, block["table_cells"], strict=True):
            if cell.row < skip:
                continue  # 续页重复表头保留原页坐标，不重复指向整表首部。
            if index >= len(merged.cells):
                return False
            target = merged.cells[index]
            if (
                target.row != rows + cell.row - skip
                or target.rowspan != cell.rowspan
                or target.tag.get_text() != cell.tag.get_text()
            ):
                return False
            # 官方合并可能展开原列。省略重复表头时不再同时接受列变化。
            for old, new in (
                (cell.column, target.column),
                (cell.end_column + 1, target.end_column + 1),
            ):
                if (omitted and old != new) or edges.setdefault(old, new) != new:
                    return False
            mapped.append((entry, target))
            index += 1
        if [edges[k] for k in sorted(edges)] != sorted(set(edges.values())):
            return False
        rows += grid.row_count - skip
    if rows != merged.row_count or index != len(merged.cells):
        return False
    # 整组核对成功后再发布，避免中途失败时留下部分整表坐标。
    for entry, target in mapped:
        entry.update(
            logical_row=target.row + 1,
            logical_column=target.column + 1,
            logical_colspan=target.colspan,
        )
    if omitted:
        header_rows = max(skips)
        for block, skip in zip(parts, skips, strict=True):
            block["table_grid_review"] = True
            block["table_repeated_header_rows"] = skip or header_rows
    return True


def _index_tables(physical: list[dict]) -> None:
    groups: list[list[dict]] = []
    previous = None
    for page in physical:
        for block in page["blocks"]:
            if block["type"] != "table_body":
                continue
            if (
                previous
                and block.get("table_prev") == previous
                and previous[0] + 1 == page["page"]
                and groups[-1][0].get("logical_html")
            ):
                groups[-1].append(block)
            else:
                groups.append([block])
            previous = [page["page"], block["index"]]
    for parts in groups:
        first = parts[0]
        if (
            first.get("continues_prev")
            or first.get("table_prev")
            or (len(parts) == 1 and first.get("logical_html"))
            or not _map_table_cells(parts)
        ):
            for block in parts:
                block["table_grid_review"] = True


def _read_image(image, bbox) -> list[dict]:
    """临时补读 MinerU 4.4.6 ocr_mode='auto' 下未强制识别的图片/图表区块。上游提供原生开关后可移除。"""
    import numpy as np
    from mineru.model.runtime.hybrid import AtomicModelName, AtomModelSingleton

    model = AtomModelSingleton().get_atom_model(AtomicModelName.OCR, lang="ch")
    w, h = image.size
    x, y, right, bottom = [round(a * b) for a, b in zip(bbox, (w, h, w, h))]
    if right <= x or bottom <= y:
        return []
    crop = image.crop((x, y, right, bottom))
    rows = model.ocr(np.asarray(crop)[:, :, ::-1].copy())[0] or []
    return [
        {
            "text": text,
            "confidence": float(score),
            "points": [[(x + px) / w, (y + py) / h] for px, py in points],
        }
        for points, (text, score) in rows
        if text.strip()
    ]


def _physical(page, render=None) -> dict:
    from docvortex.content.inline import inline_plain_text

    records = []
    image = None
    for root in page.blocks:
        for block, path in _leaves(root):
            content = block.content
            text = inline_plain_text(content) if isinstance(content, list) else content or ""
            item = {
                "index": root.index,
                "path": path,
                "type": str(block.type),
                "root": str(root.type),
                "bbox": block.bbox or root.bbox,
                "continues_prev": bool(getattr(root, "continues_prev", False)),
            }
            if block.type == "table_body":
                text = _table_content(item, text)
            if block.type == "image_body":
                item["sub_type"] = root.sub_type
            if (
                render is not None
                and block.type in {"image_body", "chart_body", "table_body"}
                and not text.strip()
                and item.get("sub_type") != "seal"
                and item["bbox"]
            ):
                if image is None:
                    image = render()
                item["ocr_lines"] = _read_image(image, item["bbox"])
                text = "\n".join(line["text"] for line in item["ocr_lines"])
            item["text"] = text
            records.append(item)
    return {"page": page.page_idx + 1, "blocks": records}


def _relationships(middle, physical: list[dict]) -> None:
    """由固定版本 DocVortex 处理续文、列表和续表，保留物理块作为证据。"""
    from docvortex.content.inline import inline_plain_text, join_inline_spans
    from docvortex.render._internal.common.planner import build_render_plan

    lookup = {
        (page["page"] - 1, item["index"], item["path"]): item
        for page in physical
        for item in page["blocks"]
    }
    # 选页范围、空页和只有印章的页都是硬边界。
    physical_by_page = {p["page"] - 1: p for p in physical}
    runs: list[list] = []
    boundary = True
    for page, raw in zip(middle.pages, physical, strict=True):
        if boundary or page.page_idx != runs[-1][-1].page_idx + 1:
            runs.append([])
        runs[-1].append(page)
        boundary = not any(
            b["text"].strip()
            and b.get("sub_type") != "seal"
            and b["type"] not in {"header", "footer", "page_number"}
            for b in raw["blocks"]
        )
    for run in runs:
        plan = build_render_plan(middle.model_copy(update={"pages": run}), include_source_map=True)
        for group in plan:
            for node in group:
                if node.removed:
                    continue
                refs = node.sources.refs
                if len(refs) < 2:
                    continue
                if node.block.type == "table":
                    body = next(c for c in node.block.content if c.type == "table_body")
                    fragments = [
                        b
                        for ref in refs
                        for b in physical_by_page[ref.page_idx]["blocks"]
                        if b["index"] == ref.block_index and b["type"] == "table_body"
                    ]
                    if len(fragments) != len(refs):
                        continue
                    fragments[0]["logical_html"] = body.content
                    for prev, curr in zip(refs, fragments[1:]):
                        curr["table_prev"] = [prev.page_idx + 1, prev.block_index]
                elif node.text_contents and len(node.text_contents) == len(refs):
                    for i, ref in enumerate(refs[1:], 1):
                        prev = refs[i - 1]
                        left = lookup.get((prev.page_idx, prev.block_index, prev.child_path))
                        right = lookup.get((ref.page_idx, ref.block_index, ref.child_path))
                        if left is None or right is None:
                            continue
                        joined = inline_plain_text(
                            join_inline_spans(node.text_contents[i - 1 : i + 1])
                        )
                        a, b = left["text"].strip(), right["text"].strip()
                        joined = joined.strip()
                        if a and b and joined.endswith(b):
                            prefix = joined[: -len(b)]
                            # 只接受可定位的原文、分隔空格或行末断词符移除。
                            if prefix in {a, a + " "} or (a.endswith("-") and prefix == a[:-1]):
                                right["join"] = {
                                    "prev": [prev.page_idx + 1, prev.block_index],
                                    "trim": len(prefix) < len(a),
                                    "separator": " " if len(prefix) > len(a) else "",
                                }


def _parse(path: Path, pages: list[int], tier: str, source_format: str) -> list[dict]:
    from contextlib import ExitStack

    import pypdfium2 as pdfium
    from mineru.parser import parse
    from PIL import Image

    is_pdf = source_format == "pdf"
    is_ofd = source_format == "ofd"
    effective_tier = "flash" if is_ofd else tier
    result = parse(
        path,
        tier=effective_tier,
        ocr_mode="auto" if (is_pdf or is_ofd) else "ocr",
        page_range=",".join(map(str, pages)) if is_pdf else "",
    )
    mid = result.middle_json
    if (mid.schema_id, mid.schema_version) != ("docvortex.middle", "2.0"):
        raise ValueError("不支持的 Middle JSON")

    if is_ofd:
        by_page = {p.page_idx + 1: p for p in mid.pages}
        if not set(pages).issubset(by_page):
            raise ValueError("OFD 解析页与输入范围不符")
        selected_pages = [by_page[n] for n in pages]
        mid = mid.model_copy(update={"pages": selected_pages})
        physical = [_physical(p, None) for p in mid.pages]
    else:
        if [p.page_idx + 1 for p in mid.pages] != (pages if is_pdf else [1]):
            raise ValueError("解析页与输入范围不符")
        with ExitStack() as stack:
            pdf = stack.enter_context(pdfium.PdfDocument(path)) if is_pdf else None

            def render(index):
                if pdf is None:
                    with Image.open(path) as im:
                        return im.convert("RGB")
                page = pdf[index]
                try:
                    bitmap = page.render(scale=2.5)
                    try:
                        return bitmap.to_pil().convert("RGB")
                    finally:
                        bitmap.close()
                finally:
                    page.close()

            physical = [_physical(p, lambda i=p.page_idx: render(i)) for p in mid.pages]

    _relationships(mid, physical)
    _index_tables(physical)
    if source_format == "image":
        physical[0]["page"] = pages[0]
    return physical


def _atomic_write_json(path: Path, payload: object) -> None:
    tmp = path.with_name(f".{path.name}.tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False, allow_nan=False), encoding="utf-8")
    tmp.replace(path)


def _validate_offline_config() -> None:
    manifest = json.loads(
        Path(__file__).with_name("mineru_manifest.json").read_text(encoding="utf-8")
    )
    if any(version(name) != v for name, v in manifest["packages"].items()):
        raise SystemExit(2)
    from mineru.config import get_config

    model = get_config().model
    if (
        model.source != "local"
        or model.small_backend not in {"auto", "onnx", "torch"}
        or model.onnx_device not in {"auto", "cpu", "gpu"}
        or bool(model.vlm.server_url)
    ):
        raise SystemExit(2)


def _resolve_runtime_info() -> dict:
    """复用 MinerU 原生设备选型（禁用在线下载），返回进程实际硬件后端摘要。"""
    from mineru.model.runtime.device_state import resolve_runtime_device
    from mineru.model.runtime.device_types import OnnxSelection, TorchDeviceSelection
    from mineru.model.runtime.onnx import get_op_num_threads

    intra = max(0, get_op_num_threads("MINERU_INTRA_OP_NUM_THREADS"))
    inter = max(0, get_op_num_threads("MINERU_INTER_OP_NUM_THREADS"))
    decision = resolve_runtime_device(
        allow_download=False,
        intra_op_num_threads=intra,
        inter_op_num_threads=inter,
    )
    sel = decision.selection
    info: dict = {
        "small_backend": decision.backend,
        "device": decision.device,
        "model_device": decision.model_device,
        "reason": sel.reason,
        "intra_op_threads": intra or 4,
        "inter_op_threads": inter or 1,
    }
    if isinstance(sel, OnnxSelection):
        info["provider"] = sel.backend if decision.device == "gpu" else "cpu"
        if sel.adapter is not None:
            info["adapter"] = getattr(sel.adapter, "name", None) or (
                f"0x{sel.adapter.vendor_id:04x}:0x{sel.adapter.device_id:04x}"
            )
            info["adapter_kind"] = getattr(sel.adapter, "kind", None)
    elif isinstance(sel, TorchDeviceSelection):
        info["provider"] = sel.device.split(":", 1)[0]
    return info


def _probe_hardware_report(out_path: Path) -> None:
    """复用 MinerU 内置只读硬件探测与校准记录读取，不加载模型或触发测速。"""
    from dataclasses import asdict

    from mineru.config import get_config
    from mineru.model.runtime.cpu_threads import effective_cpu_count
    from mineru.model.runtime.hardware import installed_packages
    from mineru.model.runtime.hardware_probe import probe_runtime
    from mineru.model.runtime.onnx_calibration_cache import inspect_calibration_record
    from mineru.model.runtime.tier_recommendation import TierHardware, tiers_for_hardware
    from mineru.types import TIERS

    cfg = get_config().model
    onnx_probe = probe_runtime("onnx")
    torch_probe = probe_runtime("torch")
    selection_probe = probe_runtime("selection")
    calibration = inspect_calibration_record()

    gpus: list[dict] = []
    ort_providers: list[str] = []
    onnx_selected: dict | None = None
    onnx_backend: str | None = None
    if onnx_probe.status == "ok" and isinstance(onnx_probe.data, dict):
        ort_providers = list(onnx_probe.data.get("providers") or [])
        onnx_backend = onnx_probe.data.get("backend")
        onnx_selected = onnx_probe.data.get("selected_device")
        seen_gpus: set[tuple] = set()
        for adapter in onnx_probe.data.get("adapters") or []:
            entry = {
                "name": adapter.get("name")
                or f"0x{adapter.get('vendor_id', 0):04x}:0x{adapter.get('device_id', 0):04x}",
                "kind": adapter.get("kind", "unknown"),
                "unified_memory": adapter.get("unified_memory"),
                "dedicated_memory_bytes": adapter.get("dedicated_memory_bytes"),
                "backend": onnx_backend,
            }
            dedup_key = (
                entry["name"],
                entry["kind"],
                entry["unified_memory"],
                entry["dedicated_memory_bytes"],
                entry["backend"],
            )
            if dedup_key not in seen_gpus:
                seen_gpus.add(dedup_key)
                gpus.append(entry)
    torch_info: dict | None = None
    if torch_probe.status == "ok" and isinstance(torch_probe.data, dict):
        torch_info = {
            "version": torch_probe.data.get("version"),
            "cuda_build": torch_probe.data.get("cuda_build"),
            "selected_device": torch_probe.data.get("selected_device"),
            "backends": torch_probe.data.get("backends"),
        }

    cpu_count = effective_cpu_count()
    accelerated = bool(
        (isinstance(onnx_selected, dict) and onnx_selected.get("device") == "gpu")
        or (
            isinstance(torch_info, dict)
            and isinstance(torch_info.get("selected_device"), dict)
            and str(torch_info["selected_device"].get("device", "cpu")).split(":", 1)[0] != "cpu"
        )
    )
    rec_set = tiers_for_hardware(TierHardware(cpu_count=cpu_count, advanced_gpu=accelerated))
    recommended_tiers = [t for t in TIERS if t in rec_set]

    report = {
        "available": True,
        "cpu_count": cpu_count,
        "recommended_tiers": recommended_tiers,
        "configured": {
            "source": cfg.source,
            "small_backend": cfg.small_backend,
            "onnx_device": cfg.onnx_device,
            "model_base_dir": cfg.base_dir,
        },
        "selection": selection_probe.data if selection_probe.status == "ok" else None,
        "onnx": {
            "status": onnx_probe.status,
            "backend": onnx_backend,
            "providers": ort_providers,
            "selected_device": onnx_selected,
            "error": onnx_probe.error,
        },
        "torch": torch_info,
        "gpus": gpus,
        "calibration": asdict(calibration),
        "packages": [asdict(pkg) for pkg in installed_packages()],
    }
    _atomic_write_json(out_path, report)


def _execute_request(request: dict, work_dir: Path) -> list[dict]:
    pages, tier = request["pages"], request["tier"]
    if tier not in {"flash", "basic", "standard", "advanced"}:
        raise ValueError(f"不支持的解析档位: {tier!r}")
    source_format = request.get("format") or ("pdf" if request.get("pdf") else "image")
    source_path = request.get("path") or request.get("pdf")
    if source_format in {"pdf", "ofd"}:
        return _parse(Path(source_path), pages, tier, source_format)
    return [_parse(work_dir / f"{page}.png", [page], tier, "image")[0] for page in pages]


def _serve_loop(runtime_info: dict) -> None:
    """常驻 JSON-Line 服务循环：stdin 接收请求，文件原子回写结果，隔离第三方 stdout 杂讯。"""
    for raw_line in sys.stdin:
        line = raw_line.strip()
        if not line:
            continue
        request = json.loads(line)
        if request.get("cmd") == "shutdown":
            break
        work_dir = Path(request["work_dir"])
        done_path = work_dir / "done.json"
        try:
            _atomic_write_json(
                work_dir / "progress.json",
                {
                    "phase": "mineru_parse",
                    "tier": request.get("tier"),
                    "page_count": len(request.get("pages") or []),
                },
            )
            output = _execute_request(request, work_dir)
            _atomic_write_json(work_dir / "result.json", output)
            _atomic_write_json(done_path, {"ok": True, "runtime": runtime_info})
        except SystemExit as exc:
            code = int(exc.code) if isinstance(exc.code, int) else 2
            _atomic_write_json(done_path, {"ok": False, "code": code, "error": "运行环境不满足离线约束"})
            raise
        except Exception as exc:  # noqa: BLE001
            _atomic_write_json(done_path, {"ok": False, "code": 1, "error": str(exc)})


def main() -> None:
    if len(sys.argv) == 3 and sys.argv[1] == "--probe-hardware":
        _validate_offline_config()
        _probe_hardware_report(Path(sys.argv[2]))
        return
    if len(sys.argv) != 2 or sys.argv[1] != "--serve":
        raise SystemExit(2)
    _validate_offline_config()
    runtime_info = _resolve_runtime_info()
    _serve_loop(runtime_info)


if __name__ == "__main__":
    main()
