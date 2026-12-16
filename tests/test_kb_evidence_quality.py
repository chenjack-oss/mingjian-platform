# -*- coding: utf-8 -*-
"""知识库来源卡片证据质量单测：dense_score 透传 / 口径字段一致 / 前端高亮与相关度契约。"""
from tests.frontend_utils import frontend_source
from pathlib import Path

import pytest


@pytest.fixture(autouse=True)
def _clean_probe():
    from src.capabilities import evidence_probe
    evidence_probe.begin()
    yield
    evidence_probe.reset()


def test_record_evidence_preserves_dense_score_and_rounds():
    from src.agent.subagents.kb_analyst import _record_evidence
    from src.capabilities import evidence_probe

    _record_evidence("kb_lookup", {
        "items": [
            {"source": "电池手册.pdf", "title": "电池手册",
             "content": "充电注意事项：温度 0-45 度", "score": 0.5,
             "dense_score": 0.783456},
            {"source": "", "title": "", "content": "x" * 400,
             "score": "0.42", "dense_score": None},
        ],
        "citations": 2,
    })
    p = evidence_probe.last()
    assert p["channel"] == "kb_lookup"
    s0, s1 = p["sources"]
    assert s0["dense_score"] == 0.7835
    assert s0["score"] == 0.5
    assert s1["score"] == 0.42 and s1["dense_score"] is None
    assert len(s1["snippet"]) == 300


def test_record_evidence_citations_fallback_keeps_dense_score():
    from src.agent.subagents.kb_analyst import _record_evidence
    from src.capabilities import evidence_probe

    _record_evidence("kb_search", {
        "citations": [{"title": "维护指南", "snippet": "每月检查电池外观",
                       "score": 0.9, "dense_score": 0.71}],
        "answer_level": "answer", "confidence": 0.8, "iterations": 1,
    })
    p = evidence_probe.last()
    assert p["sources"][0]["dense_score"] == 0.71
    assert p["sources"][0]["score"] == 0.9
    assert p["answer_level"] == "answer" and p["iterations"] == 1


def test_quality_gates_pass_dense_score_to_meta_sources():
    from src.agent.subagents.kb_analyst import _record_evidence
    from src.routing import executor

    _record_evidence("kb_lookup", {
        "items": [{"source": "电池手册.pdf", "title": "电池手册",
                   "content": "充电温度 0-45 度", "score": 1.0,
                   "dense_score": 0.7421}],
        "citations": 1,
    })
    meta = {"ok": True, "degradation": ""}
    executor.apply_quality_gates("auto", [], "答案", meta)
    assert meta["sources"][0]["dense_score"] == 0.7421
    assert meta["evidence"]["citations"] == 1


def test_kb_prefetch_to_sources_has_dense_score_and_trimmed_snippet():
    from src.routing.kb_prefetch import to_sources

    out = to_sources([{"source": "a.pdf", "title": "A", "content": "y" * 500,
                       "score": 0.3, "dense_score": 0.71}])
    assert out[0]["dense_score"] == 0.71
    assert out[0]["score"] == 0.3
    assert len(out[0]["snippet"]) == 300


def test_frontend_sources_render_score_and_highlight_contract():
    html = frontend_source()
    assert "function queryTerms" in html and "function highlightSnippet" in html
    assert "escRe(esc(t))" in html, "高亮必须先转义再包 <mark>，防注入"
    assert "相关度 " in html and "检索分 " in html
    assert "scoreTxt = '相关度 ' + ds.toFixed(2)" in html
    assert ".sources mark{" in html
