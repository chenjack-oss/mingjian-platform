# -*- coding: utf-8 -*-
"""知识库证据探针 + 深度调研自动路由单测。"""
import asyncio

import pytest


@pytest.fixture(autouse=True)
def _clean_probes():
    from src.capabilities import agentic_rag, evidence_probe
    evidence_probe.reset()
    agentic_rag.reset_probe()
    yield
    evidence_probe.reset()
    agentic_rag.reset_probe()


def test_resolve_tier_intent_research():
    from src.routing.tiers import AUTO, DIRECT, RAG, RESEARCH, resolve_tier
    d = resolve_tier(None, AUTO, query="帮我做一份关于企业 RAG 落地的深度调研报告")
    assert d.tier == RESEARCH and d.source == "intent"
    # 普通问题不能被误判成调研
    assert resolve_tier(None, AUTO, query="查一下订单 SO-9001 的状态").tier == AUTO
    assert resolve_tier(None, AUTO, query="分析一下这个表格").tier == AUTO
    # 手动/会话偏好仍然优先
    assert resolve_tier(DIRECT, AUTO, query="做一份深度调研").tier == DIRECT
    assert resolve_tier(None, RAG, query="做一份深度调研").tier == RAG


def test_evidence_probe_wraps_tool_result():
    from langchain_core.tools import StructuredTool
    from src.agent.subagents.kb_analyst import _with_evidence_probe
    from src.capabilities import evidence_probe

    async def fake_lookup(query: str = ""):
        return {"found": True, "items": [
            {"source": "手册.pdf", "content": "电池安全片段", "score": 0.88},
            {"source": "指南.pdf", "content": "另一段", "score": 0.5},
        ], "elapsed_ms": 12}

    t = StructuredTool.from_function(coroutine=fake_lookup, name="kb_lookup",
                                     description="d")
    w = _with_evidence_probe(t)
    evidence_probe.begin()
    res = asyncio.run(w.ainvoke({}))
    assert res["found"] is True
    p = evidence_probe.last() or {}
    assert p.get("channel") == "kb_lookup"
    assert p.get("citations") == 2
    assert p["sources"][0]["source"] == "手册.pdf"
    assert p["sources"][0]["snippet"] == "电池安全片段"


def test_quality_gate_merges_sources_and_marks_no_evidence():
    from src.capabilities import evidence_probe
    from src.routing import executor

    evidence_probe.begin()
    evidence_probe.set_evidence({
        "channel": "kb_lookup", "answer_level": "", "confidence": None,
        "citations": 1, "iterations": 0, "route": "", "elapsed_ms": 3,
        "sources": [{"source": "手册.pdf", "title": "", "snippet": "片段", "score": 0.9}],
    })
    meta = {}
    executor.apply_quality_gates("rag", ["task"], "回答", meta)
    assert meta["sources"][0]["source"] == "手册.pdf"
    assert meta["evidence"]["citations"] == 1
    assert evidence_probe.last() is None, "探针用完必须清掉，避免串到下一轮"

    evidence_probe.begin()
    evidence_probe.set_evidence({
        "channel": "kb_lookup", "answer_level": "", "citations": 0,
        "sources": [], "elapsed_ms": 2,
    })
    meta2 = {}
    executor.apply_quality_gates("rag", ["task"], "没查到", meta2)
    assert meta2.get("degradation") == "rag_no_evidence"
