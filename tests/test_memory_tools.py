# -*- coding: utf-8 -*-
"""M6 记忆主动查询工具（memory_search / memory_entities）验证。"""
import json

import pytest


@pytest.fixture(autouse=True)
def _env(tmp_path, monkeypatch):
    db_file = tmp_path / "test_mem.db"
    monkeypatch.setenv("MJ_DB_URL", f"sqlite:///{db_file}")
    monkeypatch.setenv("MJ_EMBEDDING_BACKEND", "mock")
    monkeypatch.delenv("NEO4J_URI", raising=False)
    from src import config as _cfg
    monkeypatch.setattr(_cfg.settings, "db_url", f"sqlite:///{db_file}")
    from src.db import engine as dbeng
    dbeng._engine = None
    dbeng._initialized = False
    dbeng.init_db()
    yield
    dbeng._engine = None
    dbeng._initialized = False


def test_memory_search_工具检索记忆():
    import asyncio
    from src import context
    from src.db import repo
    from src.capabilities.memory_tools import memory_search

    # seed 记忆（mock 向量，只验证代码路径）
    for kind, content in [("fact", "用户在做大模型应用开发"),
                          ("preference", "用户喜欢表格化输出")]:
        repo.upsert_memory("u1", "user", kind, content, importance=3,
                           vec=json.dumps([1.0, 0.0]),
                           sparse_vec=json.dumps({"a": 1.0}))

    with context.bind(user_id="u1"):
        out = asyncio.run(memory_search.ainvoke({"query": "技术栈", "limit": 5}))

    data = json.loads(out)
    assert isinstance(data, list)
    assert len(data) >= 1
    assert all("content" in d and "kind" in d for d in data)


def test_memory_search_无用户返回空():
    import asyncio
    from src.capabilities.memory_tools import memory_search

    out = asyncio.run(memory_search.ainvoke({"query": "技术栈"}))
    assert json.loads(out) == []


def test_memory_entities_工具降级返回空():
    from src.capabilities.memory_tools import memory_entities

    out = memory_entities.invoke({"name": "LangGraph", "depth": 1})
    assert json.loads(out) == []       # 无 Neo4j → 降级空


def test_tools_for_tier_direct空():
    import asyncio
    from src.agent.core import tools_for_tier

    tools = asyncio.run(tools_for_tier("direct"))
    assert tools == []                 # direct 档无工具（记忆也不挂）


def test_memory工具在tool档挂载():
    import asyncio
    from src.agent import core as _core

    async def _fake_mcp():
        return []

    monkeypatch = pytest.MonkeyPatch()
    monkeypatch.setattr(_core, "mcp_tools", _fake_mcp)
    tools = asyncio.run(_core.tools_for_tier("tool"))
    names = {getattr(t, "name", "") for t in tools}
    assert "memory_search" in names
    assert "memory_entities" in names
    monkeypatch.undo()
