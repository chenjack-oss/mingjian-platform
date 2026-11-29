# -*- coding: utf-8 -*-
"""M8 语义去重验证：高维向量余弦超过阈值 → 合并；低维/不同方向 → 不合并。"""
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


def _norm(v):
    import math
    n = math.sqrt(sum(x * x for x in v))
    return [x / n for x in v]


def test_语义去重_高维相似合并():
    from src.db import repo
    # A / B 是 128 维、几乎同方向（余弦 ~0.994）的向量 → 应合并
    a = [1.0] + [0.0] * 127
    b = _norm([0.9, 0.1] + [0.0] * 126)
    ida = repo.upsert_memory("u1", "user", "fact", "用户喜欢打篮球", vec=json.dumps(a))
    idb = repo.upsert_memory("u1", "user", "fact", "用户爱打篮球", vec=json.dumps(b))
    assert ida == idb                       # 语义相近 → 合并（返回同 id）


def test_语义去重_不同方向不合并():
    from src.db import repo
    a = [1.0] + [0.0] * 127
    c = [0.0] * 64 + [1.0] + [0.0] * 63   # 与 A 余弦 ~0 → 不同语义
    ida = repo.upsert_memory("u1", "user", "fact", "用户喜欢篮球", vec=json.dumps(a))
    idc = repo.upsert_memory("u1", "user", "fact", "用户养猫", vec=json.dumps(c))
    assert ida != idc                       # 不同方向 → 不合并


def test_语义去重_低维不生效():
    from src.db import repo
    a = json.dumps([1.0, 0.0])              # 低维（mock）向量
    ida = repo.upsert_memory("u1", "user", "fact", "A", vec=a)
    idb = repo.upsert_memory("u1", "user", "fact", "B", vec=a)
    assert ida != idb                       # 低维不做语义去重（即使向量相同）


def test_语义去重_合并保留较高importance():
    from src.db import repo
    a = [1.0] + [0.0] * 127
    b = _norm([0.9, 0.1] + [0.0] * 126)
    ida = repo.upsert_memory("u1", "user", "fact", "用户喜欢篮球", vec=json.dumps(a),
                             importance=2)
    idb = repo.upsert_memory("u1", "user", "fact", "用户爱篮球", vec=json.dumps(b),
                             importance=5)
    assert ida == idb
    rows = [r for r in repo.list_memories("u1", "user") if r["id"] == ida]
    assert rows[0]["importance"] == 5       # 合并后 importance 取较大值
