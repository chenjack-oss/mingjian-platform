# -*- coding: utf-8 -*-
"""记忆注入（inject_memories）验证：user 级 + org 级都注入，且 org 级不再只走全量。"""
import json

import pytest


@pytest.fixture(autouse=True)
def _env(tmp_path, monkeypatch):
    db_file = tmp_path / "test_mem.db"
    monkeypatch.setenv("MJ_DB_URL", f"sqlite:///{db_file}")
    monkeypatch.setenv("MJ_EMBEDDING_BACKEND", "mock")
    from src import config as _cfg
    monkeypatch.setattr(_cfg.settings, "db_url", f"sqlite:///{db_file}")
    from src.db import engine as dbeng
    dbeng._engine = None
    dbeng._initialized = False
    dbeng.init_db()
    yield
    dbeng._engine = None
    dbeng._initialized = False


def _seed():
    from src.db import repo
    repo.upsert_memory("u1", "user", "fact", "用户事实：大模型开发",
                       vec=json.dumps([1.0, 0.0]), sparse_vec=json.dumps({"a": 1.0}))
    repo.upsert_memory("o1", "org", "fact", "组织事实：内部知识库",
                       vec=json.dumps([1.0, 0.0]), sparse_vec=json.dumps({"b": 1.0}))


def test_inject_user加org都注入():
    import asyncio
    from src.agent import memory
    _seed()

    block = asyncio.run(memory.inject_memories("u1", org_id="o1", query=""))
    assert "用户事实" in block      # user 级注入
    assert "组织事实" in block      # org 级注入


def test_inject_无org_id只注入user():
    import asyncio
    from src.agent import memory
    _seed()

    block = asyncio.run(memory.inject_memories("u1", query=""))
    assert "用户事实" in block
    assert "组织事实" not in block  # 没传 org_id 不注入 org 级


def test_inject_语义检索路径也注入org(mock_embedding):
    import asyncio
    from src.agent import memory, embedding
    _seed()
    monkeypatch = mock_embedding  # bge-m3 假后端，走语义检索代码路径

    block = asyncio.run(memory.inject_memories("u1", org_id="o1", query="技术栈"))
    assert "用户事实" in block
    assert "组织事实" in block


@pytest.fixture
def mock_embedding(monkeypatch):
    """把 embedding.backend() 伪装成 bge-m3（走语义检索代码路径，但向量仍 mock）。"""
    from src.agent import embedding
    monkeypatch.setattr(embedding, "backend", lambda: "bge-m3")
    return monkeypatch
