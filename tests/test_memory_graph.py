# -*- coding: utf-8 -*-
"""M5 图存储（Neo4j）降级路径 + 关系提取解析验证。

本地无 Neo4j，测「降级静默」+「关系提取的 LLM 输出解析」（mock build_model）。
真实 Neo4j 图遍历在服务器验证。
"""
import pytest


def test_enabled无URI降级():
    from src.agent import graph_memory as g
    g._checked = False
    g._available = False
    assert g.enabled() is False  # 无 NEO4J_URI → 降级


def test_降级路径静默跳过(monkeypatch):
    monkeypatch.delenv("NEO4J_URI", raising=False)
    from src.agent import graph_memory as g
    g._checked = False
    g._available = False
    g.merge_entity("X", "tech")          # 不报错
    g.merge_relation("X", "Y", "used")   # 不报错
    assert g.related_entities("X") == []  # 返回空


def test_extract_relations解析(monkeypatch):
    import asyncio
    from src.agent import graph_memory as g

    class _Resp:
        content = '```json\n[{"from":"掌柜问数","relation":"used","to":"LangGraph"}]\n```'

    class _Model:
        async def ainvoke(self, *a, **k):
            return _Resp()

    monkeypatch.setattr("src.agent.core.build_model", lambda tier: _Model())
    out = asyncio.run(g.extract_relations("用户在掌柜问数项目用了 LangGraph"))
    assert out == [{"from": "掌柜问数", "relation": "used", "to": "LangGraph"}]


def test_extract_relations空(monkeypatch):
    import asyncio
    from src.agent import graph_memory as g

    class _Resp:
        content = "[]"

    class _Model:
        async def ainvoke(self, *a, **k):
            return _Resp()

    monkeypatch.setattr("src.agent.core.build_model", lambda tier: _Model())
    out = asyncio.run(g.extract_relations("今天天气不错"))
    assert out == []


def test_link_entities_for触发关系写图(monkeypatch, tmp_path):
    """≥2 个实体时触发关系提取 + 写图（mock graph 写函数）。"""
    import asyncio
    from src.agent import memory
    from src import config as _cfg
    db_file = tmp_path / "t.db"
    monkeypatch.setenv("MJ_DB_URL", f"sqlite:///{db_file}")
    monkeypatch.setattr(_cfg.settings, "db_url", f"sqlite:///{db_file}")
    from src.db import engine as dbeng
    dbeng._engine = None
    dbeng._initialized = False
    dbeng.init_db()

    # mock 实体提取 + 关系提取
    async def fake_ents(content):
        return [{"name": "掌柜问数", "type": "project"},
                {"name": "LangGraph", "type": "tech"}]

    async def fake_rels(content):
        return [{"from": "掌柜问数", "relation": "used", "to": "LangGraph"}]

    monkeypatch.setattr(memory, "_extract_entities", fake_ents)

    import src.agent.graph_memory as g
    calls = {"merge_entity": 0, "merge_relation": 0}
    monkeypatch.setattr(g, "merge_entity", lambda *a, **k: calls.__setitem__("merge_entity", calls["merge_entity"] + 1))
    monkeypatch.setattr(g, "merge_relation", lambda *a, **k: calls.__setitem__("merge_relation", calls["merge_relation"] + 1))
    monkeypatch.setattr(g, "extract_relations", fake_rels)

    from src.db import repo
    mid = repo.upsert_memory("u1", "user", "fact", "x")
    asyncio.run(memory._link_entities_for("u1", mid, "用户在掌柜问数项目用了 LangGraph"))

    assert calls["merge_entity"] == 2      # 两个实体节点
    assert calls["merge_relation"] == 1    # 一条关系边
    dbeng._engine = None
    dbeng._initialized = False
