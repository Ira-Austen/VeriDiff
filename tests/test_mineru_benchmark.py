"""双档复测只复用同一输入、同一环境的完整记录。"""

from __future__ import annotations

import json
from contextlib import contextmanager
from dataclasses import replace

import pytest

from backend.pipeline.fields import extract_critical_fields
from tests import benchmark_mineru_bids as bench
from tests.test_mineru import _block, _join, _page
from tests.test_review_regressions import _pdf
from tests.verify_mineru_bids import _check_boundaries


def test_revision_checks_continuation_even_when_both_inputs_match():
    pages = [
        _page(39, _block("评分", "table_body")),
        _page(40, _block("续表", "table_body", table_prev=[39, 0])),
        _page(55, _block("前文")),
        _page(56, _block("附件")),
    ]
    _check_boundaries(pages)
    with pytest.raises(AssertionError, match="续表断开"):
        _check_boundaries([pages[0], _page(40, _block("续表", "table_body")), *pages[2:]])
    with pytest.raises(AssertionError, match="附件误接"):
        _check_boundaries([*pages[:3], _page(56, _block("附件", join=_join([55, 0])))])
    with pytest.raises(AssertionError, match="误接续表"):
        _check_boundaries(
            [
                *pages[:2],
                _page(55, _block("前文", "table_body")),
                _page(56, _block("附件", "table_body", table_prev=[55, 0])),
            ]
        )
    with pytest.raises(AssertionError, match="缺少可靠正文"):
        _check_boundaries([*pages[:3], _page(56, _block("页眉", "header"))])


def test_field_source_checks_original_cell_and_uncertain_page():
    item = next(iter(extract_critical_fields("120元")))
    item = replace(item, char_start=12, char_end=16)
    block = {
        "type": "table_body",
        "index": 2,
        "path": [0],
        "text": "\t120元",
        "table_cells": [
            {
                "start": 1,
                "end": 5,
                "row": 1,
                "column": 2,
                "rowspan": 1,
                "colspan": 1,
                "logical_row": 3,
                "logical_column": 2,
                "logical_colspan": 1,
            }
        ],
    }
    path = "mineru/table_body/2.0"
    sources = bench._source_index(
        [{"page": 4, "blocks": [block]}], [(4, 12, 16, {"logical_path": path})]
    )
    region = {"unit_index": 4, "logical_path": path, "char_start": 12, "char_end": 16}
    cell = dict(region, logical_path=path + "/cell/1/2/1/1/logical/3/2/1")
    assert bench._matches_source(cell, item, sources, set())
    assert not bench._matches_source(dict(cell, unit_index=3), item, sources, set())
    assert not bench._matches_source(
        dict(cell, logical_path=cell["logical_path"] + "0"), item, sources, set()
    )
    assert not bench._matches_source(region, item, sources, set())
    assert bench._matches_source(region, item, sources, {4})
    block["text"] = "\t125元"
    assert not bench._matches_source(region, item, sources, {4})


def test_benchmark_checkpoint_and_redaction(tmp_path, monkeypatch):
    calls = []
    sample = tmp_path / "sensitive-name.pdf"
    sample.write_bytes(_pdf("private-123456元", "second"))
    runtime = {"worker_sha256": "unit-test"}
    key = {
        "sample": "S01",
        "tier": "flash",
        "count": 2,
        "pdf_sha256": bench._digest(sample),
        "runtime": runtime,
    }

    @contextmanager
    def measure():
        yield {"seconds": 1.0, "peak_rss_bytes": 512}

    def parse(**kwargs):
        calls.append(kwargs["pages"])
        block = {
            "index": 0,
            "type": "text",
            "root": "text",
            "path": [],
            "continues_prev": False,
            "bbox": [0, 0, 1, 1],
            "text": "private-123456元",
        }
        return bench.mineru.MineruParseResult(
            pages=[{"page": 1, "blocks": [block]}, {"page": 2, "blocks": []}],
            runtime={},
        )

    monkeypatch.setattr(bench, "OUTPUT", tmp_path)
    monkeypatch.setattr(bench, "_measure", measure)
    monkeypatch.setattr(bench.mineru, "verify_runtime", lambda *a, **kw: runtime)
    monkeypatch.setattr(bench.mineru, "parse_document", parse)
    first = bench._run(sample, "flash", key, False)
    assert first["checked"] == 1 and first["empty"] == [2]
    assert bench._run(sample, "flash", key, False) == first
    assert calls == [[1, 2]]
    (path,) = tmp_path.rglob("*.json")
    saved = path.read_text(encoding="utf-8")
    assert "private" not in saved and "sensitive" not in saved
    path.write_text(json.dumps(dict(first, checked=2)), encoding="utf-8")
    assert bench._run(sample, "flash", key, False)["checked"] == 1
    bench._run(sample, "flash", dict(key, checks={"diff.py": "changed"}), False)
    bench._run(sample, "basic", dict(key, tier="basic"), False)
    assert calls == [[1, 2]] * 4
    current = dict(key, checks={"diff.py": "new"})
    with pytest.raises(ValueError, match="缺少基准"):
        bench._recheck(sample, current)
    collected = bench._run(sample, "flash", current, True)
    assert bench._recheck(sample, dict(current, checks={})) == collected
    assert calls == [[1, 2]] * 5
    baseline = path.read_bytes()
    fields_update = dict(current, checks={"diff.py": "new", "fields.py": "revised"})
    with pytest.raises(ValueError, match="字段提取之外"):
        bench._recheck(sample, dict(current, checks={}), compare_fields=True)
    summarize = bench._summarize
    with monkeypatch.context() as patch:

        def visibility(*args):
            result = summarize(*args)
            reason = "MINERU_PDF_SIGNATURE_REVIEW"
            result["pages"][0]["gaps"].append(reason)
            result["gaps"][reason] += 1
            result["checked"] -= 1
            return result

        patch.setattr(bench, "_summarize", visibility)
        compared = bench._recheck(sample, current, compare_visibility=True)
        assert compared["coverage_changed_pages"] == [1] and compared["previous_checked"] == 1
        assert compared["checked"] == 0 and compared["seconds"] == 1
        assert path.read_bytes() == baseline
        with pytest.raises(ValueError, match="复核统计变化"):
            bench._recheck(sample, current)
        with pytest.raises(ValueError, match="非字段统计变化"):
            bench._recheck(sample, current, compare_fields=True)
        compared["pages"][0]["gaps"].append("MINERU_UNREADABLE_REGION")
        with pytest.raises(ValueError, match="非可见性统计变化"):
            bench._compare_visibility(collected, compared)
    with monkeypatch.context() as patch:
        patch.setattr(bench, "fields_in_block", lambda *args: [])
        changed = bench._recheck(sample, fields_update, compare_fields=True)
        assert changed["previous_fields"] == {"amount": 1} and not changed["fields"]
        assert path.read_bytes() == baseline
        with pytest.raises(ValueError, match="复核统计变化"):
            bench._recheck(sample, current)
    with monkeypatch.context() as patch:
        for error in ("fields_wrong_text", "fields_without_region"):
            patch.setattr(
                bench, "_summarize", lambda *args, key=error: {**summarize(*args), key: 1}
            )
            with pytest.raises(ValueError, match="字段定位失败"):
                bench._recheck(sample, current, compare_fields=True)
        assert path.read_bytes() == baseline
    with pytest.raises(ValueError, match="校验失败"):
        bench._recheck(sample, dict(current, pdf_sha256="changed"))
    with monkeypatch.context() as patch:
        patch.setattr(bench, "_summarize", lambda *args: {"checked": 2})
        with pytest.raises(ValueError, match="复核统计变化"):
            bench._recheck(sample, current)
    raw = path.with_suffix(".records.json")
    raw.write_text("[]", encoding="utf-8")
    with pytest.raises(ValueError, match="校验失败"):
        bench._recheck(sample, current)
    with pytest.raises(ValueError, match="校验失败"):
        bench._recheck(sample, current, compare_visibility=True)
    with pytest.raises(ValueError, match="校验失败"):
        bench._recheck(sample, current, compare_fields=True)
    assert calls == [[1, 2]] * 5
