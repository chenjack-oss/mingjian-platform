# -*- coding: utf-8 -*-
"""知识库自动预检索（KB-first）单测。"""
import asyncio

import pytest


@pytest.fixture(autouse=True)
def _clean_probe():
    from src.capabilities import evidence_probe
    evidence_probe.reset()
    yield
    evidence_probe.reset()


def _fake_res(dense_list):
    return {
        "found": True, "elapsed_ms": 7,
        "items": [
            {"source": f"手册{i}.pdf", "content": f"片段{i}",
             "score": 0.5, "dense_score": ds}
            for i, ds in enumerate(dense_list)
        ],
    }


def test_select_items_threshold_and_order():
    from src.routing import kb_prefetch as P

    items = [
        {"source": "a", "dense_score": 0.52},
        {"source": "b", "dense_score": 0.74},
        {"source": "c", "dense_score": 0.61},
        {"source": "d", "dense_score": 0.49},
        {"source": "e", "dense_score": 0.80},
    ]
    out = P.select_items(items, 0.60)
    assert [x["source"] for x in out] == ["e", "b", "c"]
    assert out[0]["dense_score"] == 0.80
    assert P.select_items(items, 0.95) == []


def test_prefetch_hit_injects_block_and_evidence(monkeypatch):
    from src.routing import kb_prefetch as P
    from src.capabilities import evidence_probe

    async def fake_lookup(query, top_k=5):
        return _fake_res([0.48, 0.72, 0.66])

    monkeypatch.setattr(P, "_lookup", fake_lookup)
    evidence_probe.begin()
    out = asyncio.run(P.prefetch("电池充电注意事项有哪些？", "auto"))
    assert out is not None
    assert "【知识库预检索结果】" in out["block"]
    assert "手册1.pdf" in out["block"]
    assert "手册0.pdf" not in out["block"], "低于阈值的片段不能注入"
    assert out["sources"][0]["source"] == "手册1.pdf"
    assert len(out["sources"]) == 2
    p = evidence_probe.last() or {}
    assert p.get("channel") == "kb_prefetch"
    assert p.get("citations") == 2
    assert p["sources"][0]["source"] == "手册1.pdf"


def test_prefetch_skips_other_tiers_and_below_threshold(monkeypatch):
    from src.routing import kb_prefetch as P

    called = {"n": 0}

    async def fake_lookup(query, top_k=5):
        called["n"] += 1
        return _fake_res([0.50, 0.51])

    monkeypatch.setattr(P, "_lookup", fake_lookup)
    # direct / tool / research 不预检索
    for tier in ("direct", "tool", "research"):
        assert asyncio.run(P.prefetch("任何问题", tier)) is None
    assert called["n"] == 0, "非 auto/rag 档不应发起检索"
    # auto 档但全部低于阈值 → 不注入
    assert asyncio.run(P.prefetch("今天天气怎么样", "auto")) is None
    assert called["n"] == 1


def test_prefetch_lookup_error_degrades_silently(monkeypatch):
    from src.routing import kb_prefetch as P

    async def boom(query, top_k=5):
        raise RuntimeError("mcp down")

    monkeypatch.setattr(P, "_lookup", boom)
    assert asyncio.run(P.prefetch("电池安全", "rag")) is None


def test_compose_input_with_prefetch_guidance():
    from src.agent.core import compose_input

    pf = {"block": "【知识库预检索结果】\n[1] 来源：手册.pdf\n片段", "sources": []}
    s = compose_input("电池安全要求？", "auto", prefetch=pf)
    assert "【知识库预检索结果】" in s and "手册.pdf" in s
    assert "只能依据所附片段作答" in s
    assert "kb-analyst / kb_lookup / kb_search" in s
    # 没命中时保持原引导语，不出现预检索约束（块内容 / 硬性约束都不应出现）
    s2 = compose_input("你好", "auto")
    assert "【知识库预检索结果】\n" not in s2
    assert "只能依据所附片段作答" not in s2
    assert "当前档位：自动" in s2
    # rag 档命中时提示不要重复调 kb-analyst
    s3 = compose_input("电池安全要求？", "rag", prefetch=pf)
    assert "不要调用 kb-analyst 重复检索" in s3


def test_kb_retrieved_counts_task_and_prefetch():
    from src.routing import executor
    from src.capabilities import evidence_probe

    evidence_probe.reset()
    assert executor.kb_retrieved([]) is False
    assert executor.kb_retrieved(["task"]) is True
    evidence_probe.begin()
    evidence_probe.set_evidence({"channel": "kb_prefetch", "citations": 2,
                                 "sources": [{"source": "手册.pdf"}]})
    assert executor.kb_retrieved([]) is True
    evidence_probe.reset()
    assert executor.kb_retrieved([]) is False
