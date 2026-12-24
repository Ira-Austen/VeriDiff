"""在本地样本目录复测两份 96 页更正版。只输出统计，不保存标书或原文。"""

from __future__ import annotations

import argparse
import json
import tempfile
import time
from collections import Counter
from pathlib import Path

from fastapi.testclient import TestClient

from backend.adapters.mineru_adapter import build_document, verify_runtime
from backend.adapters.pdf_adapter import PdfAdapter
from backend.main import create_app
from tests.test_review_regressions import _body, _file, _run

DIFFERENCES = {10, 11, 12, 16, 17, 18, 19, 39}
SAMPLE_PAGES = (10, 11, 12, 16, 17, 18, 19, 38, 39, 40, 55, 56)
REVIEW_PAGES = {62, 69, 71, 72, 76, 77, 78, 87, 89, 90, 91, 95}
LOCATION = (
    "side",
    "extraction_id",
    "unit_index",
    "char_start",
    "char_end",
    "utf16_start",
    "utf16_end",
    "granularity",
    "polygon_json",
    "logical_path",
)


def _check_coverage(summary: dict, pair: dict, full: bool) -> None:
    expected = Counter(
        (pair[side], page, "MINERU_TEXT_COVERAGE_REVIEW")
        for side in ("input_a_id", "input_b_id")
        for page in (REVIEW_PAGES if full else ())
    )
    for result in (summary, pair):
        assert result["selected_units"] == (192 if full else 24)
        assert result["fully_checked_units"] == (168 if full else 24)
        assert result["outcome"] == "CHANGES_FOUND"
        gaps = Counter((g["input_id"], g["page"], g["reason"]) for g in result["gaps"])
        assert gaps == expected, "待核页或原因与人工复核基线不同"


def _check_boundaries(units: list[dict]) -> None:
    """两侧发生相同的错误续接时，差异事件本身无法察觉。"""
    doc, uncertain = build_document(units, separate_hf=True, is_pdf=True)
    starts = {page: lo for page, lo, _ in doc.page_spans}
    required = {39, 40, 55, 56}
    assert required <= starts.keys() and not required & uncertain, "续表或附件页缺少可靠正文"
    groups = [{doc.paragraphs[i][3] for i in group} for group in doc.table_groups]
    assert any({39, 40} <= pages for pages in groups), "第 39–40 页续表断开"
    assert not any({55, 56} <= pages for pages in groups), "第 55–56 页误接续表"
    assert not any(lo < starts[56] < hi for _, lo, hi, _ in doc.paragraphs), "附件误接前页正文"


def _check_frozen_pages(
    client: TestClient, summary: dict, pair: dict, pages: tuple[int, ...], *, cached: bool
) -> dict:
    bindings = {}
    with client.app.state.db.read_connection() as conn:
        events = conn.execute(
            """
            SELECT payload_json FROM job_events
            WHERE job_id = ? AND stage = 'EXTRACT' AND event_type = 'WORK_ITEM_COMMITTED'
            """,
            (summary["job_id"],),
        )
        commits = [json.loads(row["payload_json"]) for row in events]
        expected = Counter(
            (pair[key], page) for key in ("input_a_id", "input_b_id") for page in pages
        )
        assert Counter((e["input_id"], e["page"]) for e in commits) == expected, "提取页不一致"
        assert all(e["cache_hit"] is cached for e in commits), "逐页缓存命中状态异常"
        for side, key in (("A", "input_a_id"), ("B", "input_b_id")):
            rows = conn.execute(
                """
                SELECT ru.unit_index, ru.extraction_id, e.geometry_json
                FROM result_units ru JOIN extractions e USING (extraction_id)
                WHERE ru.result_id = ? AND ru.input_id = ? ORDER BY ru.unit_index
                """,
                (summary["result_id"], pair[key]),
            ).fetchall()
            assert tuple(row["unit_index"] for row in rows) == pages, "冻结页与选页不一致"
            units = []
            for row in rows:
                unit = json.loads(row["geometry_json"])
                assert unit["page"] == row["unit_index"] and unit["seals_separated"] is True
                bindings[side, unit["page"]] = row["extraction_id"]
                units.append(unit)
            _check_boundaries(units)
    print(
        "双侧续表和附件边界通过，缓存命中",
        len(bindings) if cached else 0,
        "/",
        len(bindings),
        flush=True,
    )
    return bindings


def _check_evidence(events: list[dict], bindings: dict) -> None:
    for event in events:
        assert event["anchors"], "差异证据缺少原页定位"
        for anchor in event["anchors"]:
            key = anchor["side"], anchor["unit_index"]
            assert anchor["extraction_id"] == bindings[key], "证据与原页提取记录不一致"
            assert anchor["unit_index"] in DIFFERENCES, "已知差异页之外出现额外证据"
    for channel in ("text", "visual", "header_footer"):
        pages = {
            anchor["unit_index"]
            for event in events
            if event["channel"] == channel
            for anchor in event["anchors"]
        }
        print(channel, sorted(pages), flush=True)
        assert pages == (set() if channel == "header_footer" else DIFFERENCES)
    scores = [
        event
        for event in events
        if event["field"] == "score" and any(a["unit_index"] == 39 for a in event["anchors"])
    ]
    assert len(scores) == 7
    positions = Counter()
    for event in scores:
        anchors = event["anchors"]
        assert [a["side"] for a in anchors] == ["A", "B"]
        assert all(a["unit_index"] == 39 and a["polygon_json"] for a in anchors)
        paths = [a["logical_path"].split("/cell/")[-1] for a in anchors]
        assert paths[0] == paths[1] and "/logical/" in paths[0]
        physical, logical = paths[0].split("/logical/")
        assert physical.split("/")[:2] == logical.split("/")[:2]
        row, column = map(int, physical.split("/")[:2])
        positions[row, column, event["old"], event["new"]] += 1
    assert positions == Counter(
        [
            (1, 2, "19.0", "18.7"),
            (1, 3, "1", "1.7"),
            (1, 3, "19", "1 8.7"),
            (2, 2, "9.15", "9.39"),
            (2, 3, "9.15", "9.39"),
            (3, 2, "8.85", "8.91"),
            (3, 3, "8.85", "8.91"),
        ]
    )
    print("第 39 页评分双侧定位", len(scores), flush=True)


def _verify(client: TestClient, files: list[Path], full: bool) -> None:
    pid = client.post("/api/v1/projects", json={"name": "本地标书复测"}).json()["project_id"]
    project = client, f"/api/v1/projects/{pid}"
    pages = tuple(range(1, 97)) if full else SAMPLE_PAGES
    inputs = [
        _file(
            project,
            files[i].read_bytes(),
            f"S{i + 1:02}.pdf",
            role=role,
            scope={"pages": "1-96" if full else ",".join(map(str, pages))},
        )
        for i, role in ((8, "reference"), (9, "target"))
    ]
    body = _body(
        inputs,
        ("text", "critical_fields", "header_footer", "visual"),
        overrides={"ocr": {"engine": "mineru", "enabled": True}},
    )
    previous = None
    for stage in ("首次", "缓存复测"):
        start = time.monotonic()
        base, summary, pair, events = _run(project, body)
        print(
            stage,
            round(time.monotonic() - start, 2),
            "秒",
            summary["coverage"],
            summary["fully_checked_units"],
            "/",
            summary["selected_units"],
            Counter(g["reason"] for g in summary["gaps"]),
            flush=True,
        )
        assert summary["actual_backend"]["ocr_engine"] == "mineru"
        assert summary["actual_backend"]["tier"] == "basic"
        _check_coverage(summary, pair, full)
        bindings = _check_frozen_pages(client, summary, pair, pages, cached=previous is not None)
        _check_evidence(events, bindings)
        # 两次任务的输入和证据编号不同，原页、区间、区域框和缓存提取记录应一致。
        result = (
            summary["coverage"],
            bindings,
            Counter(
                (
                    e["channel"],
                    e["type"],
                    e["field"],
                    e["old"],
                    e["new"],
                    tuple(tuple(a[key] for key in LOCATION) for a in e["anchors"]),
                )
                for e in events
            ),
        )
        if previous is not None:
            assert previous == result, "两轮覆盖、比对内容或定位不一致"
        previous = result
        export = client.post(base + "/exports", json={"format": "json", "reveal_images": False})
        assert export.status_code == 202
        report = client.get(export.json()["download_url"]).json()
        assert not report["images"]
        evidence = {e["evidence_id"]: e["anchors"] for e in events}
        saved = report["pairs"][0]["evidence"]
        assert len(saved) == len(events)
        assert {e["evidence_id"] for e in saved} == evidence.keys()
        for item in saved:
            actual = evidence[item["evidence_id"]]
            for anchor, live in zip(item["anchors"], actual, strict=True):
                assert set(LOCATION) <= anchor.keys()
                assert anchor == {k: live[k] for k in anchor}
        print("导出定位一致，证据条数", len(saved), flush=True)


def _verify_cross_medium(client: TestClient, files: list[Path]) -> None:
    """在本地样本目录复测 S07（89 页电子版）vs S08（90 页盖章扫描版）跨介质找异。只输出脱敏统计。"""
    pid = client.post("/api/v1/projects", json={"name": "本地跨介质标书复测"}).json()["project_id"]
    project = client, f"/api/v1/projects/{pid}"
    inputs = [
        _file(project, files[6].read_bytes(), "S07.pdf", role="reference", scope={"pages": "1-89"}),
        _file(project, files[7].read_bytes(), "S08.pdf", role="target", scope={"pages": "1-90"}),
    ]
    body = _body(
        inputs,
        ("text", "critical_fields", "header_footer", "visual"),
        overrides={"ocr": {"engine": "mineru", "enabled": True}},
    )
    previous = None
    for stage in ("首次", "缓存复测"):
        start = time.monotonic()
        base, summary, pair, events = _run(project, body)
        elapsed = round(time.monotonic() - start, 2)
        gap_counts = Counter(g["reason"] for g in summary["gaps"])
        by_channel = Counter(e["channel"] for e in events)
        by_type = Counter((e["channel"], e["type"]) for e in events)
        field_counts = Counter(
            (e["field"], bool(e["old"]), bool(e["new"]))
            for e in events
            if e["channel"] == "critical_fields"
        )
        print(
            stage,
            elapsed,
            "秒",
            summary["coverage"],
            summary["fully_checked_units"],
            "/",
            summary["selected_units"],
            "gaps=",
            dict(gap_counts),
            flush=True,
        )
        print("通道分布", dict(by_channel), "事件分布", dict(by_type), flush=True)
        print("关键字段分布", dict(field_counts), flush=True)
        assert summary["actual_backend"]["ocr_engine"] == "mineru"
        assert summary["actual_backend"]["tier"] == "basic"
        assert summary["selected_units"] == pair["selected_units"] == 179
        assert summary["coverage"] == pair["coverage"] == "PARTIAL"
        assert summary["outcome"] == pair["outcome"] == "CHANGES_FOUND"

        bindings = {}
        with client.app.state.db.read_connection() as conn:
            commits = [
                json.loads(row["payload_json"])
                for row in conn.execute(
                    """
                    SELECT payload_json FROM job_events
                    WHERE job_id = ? AND stage = 'EXTRACT' AND event_type = 'WORK_ITEM_COMMITTED'
                    """,
                    (summary["job_id"],),
                )
            ]
            expected_commits = Counter(
                [(pair["input_a_id"], p) for p in range(1, 90)]
                + [(pair["input_b_id"], p) for p in range(1, 91)]
            )
            assert Counter((e["input_id"], e["page"]) for e in commits) == expected_commits
            assert all(e["cache_hit"] is (previous is not None) for e in commits)
            for side, key, count in (("A", "input_a_id", 89), ("B", "input_b_id", 90)):
                rows = conn.execute(
                    """
                    SELECT ru.unit_index, ru.extraction_id, e.geometry_json
                    FROM result_units ru JOIN extractions e USING (extraction_id)
                    WHERE ru.result_id = ? AND ru.input_id = ? ORDER BY ru.unit_index
                    """,
                    (summary["result_id"], pair[key]),
                ).fetchall()
                assert tuple(row["unit_index"] for row in rows) == tuple(range(1, count + 1))
                for row in rows:
                    unit = json.loads(row["geometry_json"])
                    assert unit["page"] == row["unit_index"] and unit["seals_separated"] is True
                    bindings[side, unit["page"]] = row["extraction_id"]

        for event in events:
            assert event["anchors"], "跨介质差异证据缺少原页定位"
            for anchor in event["anchors"]:
                assert anchor["extraction_id"] == bindings[anchor["side"], anchor["unit_index"]]

        result = (
            summary["coverage"],
            summary["fully_checked_units"],
            gap_counts,
            bindings,
            Counter(
                (
                    e["channel"],
                    e["type"],
                    e["field"],
                    e["old"],
                    e["new"],
                    tuple(tuple(a[key] for key in LOCATION) for a in e["anchors"]),
                )
                for e in events
            ),
        )
        if previous is not None:
            assert previous == result, "两轮跨介质覆盖、比对内容或定位不一致"
        previous = result

        export = client.post(
            base + "/exports",
            json={"format": "json", "reveal_images": False, "reveal_text": False, "reveal_comments": False},
        )
        assert export.status_code == 202
        report = client.get(export.json()["download_url"]).json()
        assert not report["images"]
        saved = report["pairs"][0]["evidence"]
        assert len(saved) == len(events)
        evidence = {e["evidence_id"]: e["anchors"] for e in events}
        assert {e["evidence_id"] for e in saved} == evidence.keys()
        for item in saved:
            for anchor, live in zip(item["anchors"], evidence[item["evidence_id"]], strict=True):
                assert set(LOCATION) <= anchor.keys()
                assert anchor == {k: live[k] for k in anchor}
        print("跨介质脱敏导出定位一致，证据条数", len(saved), flush=True)

        affine_pages = sorted(
            {
                (a["unit_index"], b["unit_index"])
                for e in events
                if e["channel"] == "visual" and e["type"] == "VISUAL_DIFF"
                for a in e["anchors"]
                if a["side"] == "A"
                for b in e["anchors"]
                if b["side"] == "B" and a["unit_index"] > 1
            }
        )
        assert affine_pages, "跨介质配准未产生跨尺寸视觉差异页"
        sample_a, sample_b = affine_pages[0]
        vis = client.get(
            f"{base}/pairs/{pair['pair_id']}/visual",
            params={"page_a": sample_a, "page_b": sample_b},
        )
        assert vis.status_code == 200, vis.text
        vis_payload = vis.json()
        reg = vis_payload.get("registration") or {}
        assert reg.get("method") == "affine_block_ncc" and reg.get("reliable") is True
        assert vis_payload.get("aligned_b_data_uri", "").startswith("data:image/png;base64,")
        vis_cached = client.get(
            f"{base}/pairs/{pair['pair_id']}/visual",
            params={"page_a": sample_a, "page_b": sample_b},
        )
        assert vis_cached.status_code == 200
        assert vis_cached.json()["cache_hit"] is True
        assert vis_cached.json()["overlay_data_uri"] == vis_payload["overlay_data_uri"]
        assert vis_cached.json()["aligned_b_data_uri"] == vis_payload["aligned_b_data_uri"]
        print(
            "跨介质视觉叠图与缓存命中通过",
            f"p{sample_a}/p{sample_b}",
            f"rmse={reg.get('reprojection_error_px')}",
            f"ncc={reg.get('ncc_score')}",
            f"overlap={reg.get('overlap_ratio')}",
            flush=True,
        )


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("root", type=Path, help="10 份标书所在的本地目录")
    parser.add_argument("--full", action="store_true", help="检查两份更正版全部 192 页")
    parser.add_argument(
        "--cross-medium",
        action="store_true",
        help="检查 S07（89 页电子版）vs S08（90 页盖章扫描版）共 179 页跨介质找异",
    )
    args = parser.parse_args()
    root = args.root.resolve(strict=True)
    files = sorted(root.rglob("*.pdf"), key=lambda p: p.relative_to(root).as_posix().casefold())
    if len(files) != 10:
        raise ValueError("请核对样本目录中的 PDF 数量")
    if args.cross_medium:
        with PdfAdapter(files[6]) as s07, PdfAdapter(files[7]) as s08:
            if (s07.page_count, s08.page_count) != (89, 90):
                raise ValueError("S07、S08 应分别为 89 页和 90 页，请核对样本顺序")
    else:
        for path in files[8:]:
            with PdfAdapter(path) as pdf:
                if pdf.page_count != 96:
                    raise ValueError("S09、S10 应均为 96 页，请核对样本顺序")
    print("本地 MinerU", verify_runtime()["mineru"], flush=True)
    with (
        tempfile.TemporaryDirectory(dir=Path("runtime").resolve()) as work,
        TestClient(create_app(data_dir=Path(work))) as client,
    ):
        if args.cross_medium:
            _verify_cross_medium(client, files)
        else:
            _verify(client, files, args.full)


if __name__ == "__main__":
    main()
