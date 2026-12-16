# -*- coding: utf-8 -*-
"""延迟优化单测：auto 简单问题快路径 / 快模型装配 / 预检索 raw_call / 预热函数。"""
import asyncio


def test_resolve_effective_model_simple_fast_path(monkeypatch):
    from src.agent import core
    from src.config import settings
    monkeypatch.setattr(settings, "llm_model", "deepseek-v4-pro")
    monkeypatch.setattr(settings, "llm_model_fast", "deepseek-flash")

    # auto + 未选模型 + 简单问题 → 快模型哨兵
    assert core.resolve_effective_model("auto", "", "1+1等于几？") == core.FAST_MODEL_SENTINEL
    # 复杂问题（含复杂意图词）→ 保持默认主模型
    assert core.resolve_effective_model("auto", "", "帮我分析对比 RAG 和微调的落地成本与方案") == ""
    # 用户显式选了模型 → 尊重用户选择
    assert core.resolve_effective_model("auto", "qwen-plus", "1+1等于几？") == "qwen-plus"
    # 非 auto 档 / 备用 provider → 不干预
    assert core.resolve_effective_model("rag", "", "1+1等于几？") == ""
    assert core.resolve_effective_model("auto", "", "1+1等于几？", provider=object()) == ""
    # 没配快模型 → 不切
    monkeypatch.setattr(settings, "llm_model_fast", "")
    assert core.resolve_effective_model("auto", "", "1+1等于几？") == ""


def test_build_model_fast_sentinel_uses_fast_model(monkeypatch):
    from src.agent import core
    from src.config import settings
    monkeypatch.setattr(settings, "llm_api_key", "dk")
    monkeypatch.setattr(settings, "llm_base_url", "https://ds.example")
    monkeypatch.setattr(settings, "llm_model", "deepseek-v4-pro")
    monkeypatch.setattr(settings, "llm_model_fast", "deepseek-flash")
    monkeypatch.setattr(settings, "llm_circuit_enabled", False)
    core._models.clear()
    try:
        m = core.build_model("auto", model_id=core.FAST_MODEL_SENTINEL)
        assert m.model_name == "deepseek-flash"
        assert m.openai_api_base.rstrip("/") == "https://ds.example"
        m2 = core.build_model("auto", model_id="")
        assert m2.model_name == "deepseek-v4-pro"
        assert m is not m2, "缓存键必须区分快路径哨兵与默认模型"
    finally:
        core._models.clear()


def test_prefetch_lookup_uses_raw_call_when_rag_present(monkeypatch):
    from src.mcp_client import client as mc
    from src.routing import kb_prefetch as P

    calls = {"raw": 0, "langchain": 0}

    async def fake_raw(tool, args, server="business"):
        calls["raw"] += 1
        assert tool == "kb_lookup" and server == "rag" and args["query"] == "电池安全"
        return {"found": True, "items": [{"source": "手册", "dense_score": 0.75}]}, 12.0

    async def fake_langchain(*a, **k):
        calls["langchain"] += 1
        return []

    monkeypatch.setattr(mc, "server_names", lambda: ["business", "rag"])
    monkeypatch.setattr(mc, "raw_call", fake_raw)
    monkeypatch.setattr(mc, "langchain_tools", fake_langchain)
    out = asyncio.run(P._lookup("电池安全"))
    assert out["found"] is True
    assert calls == {"raw": 1, "langchain": 0}, "有 rag server 时应直连 raw_call，不 list_tools 重建工具"


def test_embedding_warm_mock_backend_noop(monkeypatch):
    from src.agent import embedding
    monkeypatch.setattr(embedding, "backend", lambda: "mock")
    assert embedding.warm() is False


def test_model_label_reflects_fast_path(monkeypatch):
    from src.config import settings
    from src.session.service import _model_label
    monkeypatch.setattr(settings, "llm_model", "deepseek-v4-pro")
    monkeypatch.setattr(settings, "llm_model_fast", "deepseek-flash")
    # 简单 auto 问句 → 记账/缓存 key/meta 必须记快模型，不能记成 pro
    assert _model_label("auto", "", "1+1等于几？") == "deepseek-flash"
    # 复杂问句 → 默认主模型
    assert _model_label("auto", "", "帮我分析对比 RAG 和微调的成本与方案") == "deepseek-v4-pro"
    # 用户显式选模型 → 尊重选择
    assert _model_label("auto", "qwen-plus", "1+1等于几？") == "qwen-plus"
    # direct 档本来就快模型
    assert _model_label("direct", "") == "deepseek-flash"


def test_warmup_runtime_calls_embedding_and_three_graphs(monkeypatch):
    """回归：on_startup 里新建预热 task 曾因 server.py 漏 import asyncio 而静默失败。"""
    import asyncio
    from src.api import server
    from src.agent import core, embedding

    calls = []
    monkeypatch.setattr(embedding, "warm", lambda: calls.append("emb") or True)

    async def fake_get(tier, effort="", provider=None, model_id=""):
        calls.append((tier, model_id))
        return object()

    monkeypatch.setattr(core, "get_graph", fake_get)
    asyncio.run(server._warmup_runtime())
    assert "emb" in calls, "warmup 必须先调用 embedding.warm（否则 embedding 懒加载成本仍落在首问）"
    assert ("direct", "") in calls
    assert ("auto", "") in calls
    assert ("auto", core.FAST_MODEL_SENTINEL) in calls
