# -*- coding: utf-8 -*-
"""记忆向量化 + 语义检索（M1）核心逻辑验证。

本地无 torch，embedding 走 mock（hash 向量），所以这里不测「语义质量」，
只测「检索代码路径」：余弦相似度数学、向量落库、相似度排序、多租户隔离、
mock 后端的确定性。
"""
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
    dbeng._engine = None          # 重置 engine 单例，否则测试间共享同一个 DB 文件
    dbeng._initialized = False
    dbeng.init_db()
    yield
    dbeng._engine = None
    dbeng._initialized = False


def test_cosine数学():
    from src.db.repo import _cosine
    assert _cosine([1, 0], [1, 0]) == pytest.approx(1.0)
    assert _cosine([1, 0], [0, 1]) == pytest.approx(0.0)
    assert _cosine([1, 1], [1, 1]) == pytest.approx(1.0)
    assert _cosine([], [1]) == 0.0
    assert _cosine([1], [1, 2]) == 0.0  # 维度不一致


def test_mock_dense确定性():
    from src.agent import embedding
    assert embedding.backend() == "mock"
    a = embedding.encode_dense("用户喜欢表格")
    b = embedding.encode_dense("用户喜欢表格")
    c = embedding.encode_dense("别的内容")
    assert len(a) == 1024
    assert a == b          # 同文本同向量
    assert a != c          # 不同文本不同向量


def test_upsert_memory带vec落库():
    from src.db import repo
    vec = json.dumps([0.1, 0.2, 0.3])
    mid = repo.upsert_memory("u1", "user", "fact", "用户是数据科学专业",
                             vec=vec, importance=3)
    rows = repo.list_memories("u1", "user")
    assert any(r["id"] == mid and r["vec"] == vec for r in rows)


def test_search语义检索相似度排序():
    from src.db import repo
    # 三条记忆，vec 分别朝向 x / y / x 方向
    repo.upsert_memory("u1", "user", "fact", "A", vec=json.dumps([1.0, 0.0]))
    repo.upsert_memory("u1", "user", "fact", "B", vec=json.dumps([0.0, 1.0]))
    repo.upsert_memory("u1", "user", "fact", "C", vec=json.dumps([0.9, 0.1]))
    # query 朝 x 方向 → A、C 应排前面，B 排最后
    hits = repo.search_memories_by_vec("u1", "user", [1.0, 0.0], limit=5)
    assert len(hits) == 3
    assert hits[0]["content"] in ("A", "C")
    assert hits[-1]["content"] == "B"


def test_search多租户隔离():
    from src.db import repo
    repo.upsert_memory("u1", "user", "fact", "u1的", vec=json.dumps([1.0, 0.0]))
    repo.upsert_memory("u2", "user", "fact", "u2的", vec=json.dumps([1.0, 0.0]))
    hits = repo.search_memories_by_vec("u1", "user", [1.0, 0.0])
    assert all(h["content"] == "u1的" for h in hits)
    assert len(hits) == 1


def test_inject_mock回退全量():
    import asyncio
    from src.agent import memory
    from src.db import repo
    repo.upsert_memory("u1", "user", "preference", "喜欢表格", importance=5)
    repo.upsert_memory("u1", "user", "fact", "数据科学专业", importance=3)
    block = asyncio.run(memory.inject_memories("u1", query="随便问"))
    # mock 后端回退全量，两条都注入
    assert "喜欢表格" in block
    assert "数据科学专业" in block
    assert "无关请忽略" in block
