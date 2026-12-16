# -*- coding: utf-8 -*-
"""预检索阈值回归：0.60 边界 / 排序截断 / 未命中不写探针 / 开关 / 异常降级。"""
import asyncio

import pytest


@pytest.fixture(autouse=True)
def _clean_probe():
    from src.capabilities import evidence_probe
    evidence_probe.begin()
    yield
    evidence_probe.reset()


def _res(items, found=True, elapsed_ms=7):
    return {"found": found, "elapsed_ms": elapsed_ms, "items": items}


def _item(i, ds):
    return {"source": f"doc{i}.pdf", "title": f"文档{i}",
            "content": f"片段{i}", "score": 0.5, "dense_score": ds}


def test_threshold_boundary_inclusive_at_060(monkeypatch):
    from src.routing import kb_prefetch as P
    from src.capabilities import evidence_probe

    async def fake_lookup(query, top_k=5):
        return _res([_item(1, 0.59), _item(2, 0.60), _item(3, 0.61)])

    monkeypatch.setattr(P, "_lookup", fake_lookup)
    out = asyncio.run(P.prefetch("电池充电注意事项", "auto"))
    assert out is not None
    names = [s["source"] for s in out["sources"]]
    assert names == ["doc3.pdf", "doc2.pdf"], "0.60 边界应保留（>= 阈值），0.59 过滤，按相关度降序"
    assert evidence_probe.last()["citations"] == 2


def test_top5_limit_and_descending_order(monkeypatch):
    from src.routing import kb_prefetch as P

    scores = [0.63, 0.91, 0.60, 0.88, 0.70, 0.99, 0.65]
    async def fake_lookup(query, top_k=5):
        return _res([_item(i, ds) for i, ds in enumerate(scores)])

    monkeypatch.setattr(P, "_lookup", fake_lookup)
    out = asyncio.run(P.prefetch("电池充电注意事项", "rag"))
    assert out is not None
    got = [s["dense_score"] for s in out["sources"]]
    assert got == [0.99, 0.91, 0.88, 0.70, 0.65]
    assert len(out["sources"]) == 5


def test_below_threshold_does_not_inject_or_set_evidence(monkeypatch):
    from src.routing import kb_prefetch as P
    from src.capabilities import evidence_probe

    async def fake_lookup(query, top_k=5):
        return _res([_item(1, 0.52), _item(2, 0.48)])

    monkeypatch.setattr(P, "_lookup", fake_lookup)
    out = asyncio.run(P.prefetch("介绍一下 Kubernetes 调度器原理", "auto"))
    assert out is None
    assert evidence_probe.last() is None, "未过阈值不能写证据探针，否则会误标有来源"


def test_custom_threshold_from_settings(monkeypatch):
    from src.config import settings
    from src.routing import kb_prefetch as P

    monkeypatch.setattr(settings, "kb_prefetch_min_score", 0.75)

    async def fake_lookup(query, top_k=5):
        return _res([_item(1, 0.74), _item(2, 0.75), _item(3, 0.80)])

    monkeypatch.setattr(P, "_lookup", fake_lookup)
    out = asyncio.run(P.prefetch("电池充电注意事项", "auto"))
    assert out is not None
    assert [s["dense_score"] for s in out["sources"]] == [0.80, 0.75]


def test_switch_off_and_not_found_skip_lookup(monkeypatch):
    from src.config import settings
    from src.routing import kb_prefetch as P

    called = []

    async def fake_lookup(query, top_k=5):
        called.append(query)
        return _res([], found=False)

    monkeypatch.setattr(P, "_lookup", fake_lookup)

    # 开关关闭：不调检索
    monkeypatch.setattr(settings, "kb_prefetch", False)
    assert asyncio.run(P.prefetch("电池充电注意事项", "auto")) is None
    assert called == []

    # found=False：不注入
    monkeypatch.setattr(settings, "kb_prefetch", True)
    assert asyncio.run(P.prefetch("电池充电注意事项", "auto")) is None
    assert called == ["电池充电注意事项"]

    # 显式不支持的档位（direct/tool/research）不预检索
    called.clear()
    for t in ("direct", "tool", "research"):
        assert asyncio.run(P.prefetch("电池充电注意事项", t)) is None
    assert called == []


def test_lookup_error_degrades_silently(monkeypatch):
    from src.routing import kb_prefetch as P

    async def boom(query, top_k=5):
        raise RuntimeError("mcp down")

    monkeypatch.setattr(P, "_lookup", boom)
    assert asyncio.run(P.prefetch("电池充电注意事项", "auto")) is None


def test_select_items_tolerates_bad_items():
    from src.routing.kb_prefetch import select_items

    items = ["not-a-dict", None, {"source": "a", "content": "x"},
             {"source": "b", "content": "y", "dense_score": "bad"},
             {"source": "c", "content": "z", "dense_score": "0.71"}]
    out = select_items(items, 0.60)
    assert len(out) == 1 and out[0]["source"] == "c"
    assert out[0]["dense_score"] == 0.71
