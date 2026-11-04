# -*- coding: utf-8 -*-
"""M3 多信号检索（dense + sparse 双路召回 + importance/recency 排序）验证。"""
import datetime as dt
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


def test_sparse_cos数学():
    from src.db.repo import _sparse_cos
    assert _sparse_cos({"a": 1.0}, {"a": 1.0}) == pytest.approx(1.0)
    assert _sparse_cos({"a": 1.0}, {"b": 1.0}) == pytest.approx(0.0)  # 无公共词项
    assert _sparse_cos({"a": 1.0, "b": 1.0}, {"a": 1.0}) > 0.0  # 部分命中


def test_recency时间衰减():
    from src.db.repo import _recency
    now = dt.datetime(2026, 11, 4, tzinfo=dt.timezone.utc)
    # 现在：recency ≈ 1
    assert _recency(now, now, "episode") == pytest.approx(1.0)
    # 7 天前的 episode：半衰期 7 天 → 0.5
    old = now - dt.timedelta(days=7)
    assert _recency(old, now, "episode") == pytest.approx(0.5)
    # 7 天前的 fact：半衰期 90 天 → 接近 1（衰减慢）
    assert _recency(old, now, "fact") > 0.9


def test_fuse权重按kind():
    from src.db.repo import _fuse
    # fact 的 dense 权重最高：dense=1 其余=0 时，fact 分最高
    f_fact = _fuse(1.0, 0.0, 0.0, 0.0, 0.0, "fact")
    f_ep = _fuse(1.0, 0.0, 0.0, 0.0, 0.0, "episode")
    assert f_fact > f_ep
    # episode 的 rec 权重最高：rec=1 其余=0 时，episode 分最高
    r_ep = _fuse(0.0, 0.0, 0.0, 1.0, 0.0, "episode")
    r_fact = _fuse(0.0, 0.0, 0.0, 1.0, 0.0, "fact")
    assert r_ep > r_fact


def test_search双路召回_sparse命中区分精确名词():
    from src.db import repo
    # dense 相同（语义无法区分），只有 sparse 能区分「问数」vs「智库」
    repo.upsert_memory("u1", "user", "fact", "掌柜问数",
                       vec=json.dumps([1.0, 0.0]),
                       sparse_vec=json.dumps({"掌柜": 1.0, "问数": 1.0}))
    repo.upsert_memory("u1", "user", "fact", "掌柜智库",
                       vec=json.dumps([1.0, 0.0]),
                       sparse_vec=json.dumps({"掌柜": 1.0, "智库": 1.0}))
    hits = repo.search_memories(
        "u1", "user", [1.0, 0.0],
        query_sparse={"问数": 1.0}, limit=5)
    assert len(hits) == 2
    assert hits[0]["content"] == "掌柜问数"   # sparse 命中「问数」的排前
    assert hits[0]["_sparse"] > hits[1]["_sparse"]


def test_search_recency_episode衰减快():
    from src.db import repo
    now = dt.datetime(2026, 11, 4, tzinfo=dt.timezone.utc)
    old_ts = now - dt.timedelta(days=30)   # 30 天前的 episode（半衰期 7 天 → 衰减到 ~0.05）
    new_ts = now - dt.timedelta(days=1)    # 1 天前的 episode（~0.9）
    repo.upsert_memory("u1", "user", "episode", "旧会话",
                       vec=json.dumps([1.0, 0.0]), occurred_at=old_ts)
    repo.upsert_memory("u1", "user", "episode", "新会话",
                       vec=json.dumps([1.0, 0.0]), occurred_at=new_ts)
    hits = repo.search_memories("u1", "user", [1.0, 0.0], limit=5, now=now)
    assert hits[0]["content"] == "新会话"    # 新会话 recency 高，排前


def test_search_importance偏好加权():
    from src.db import repo
    now = dt.datetime(2026, 11, 4, tzinfo=dt.timezone.utc)
    repo.upsert_memory("u1", "user", "preference", "重要偏好",
                       vec=json.dumps([1.0, 0.0]), importance=5)
    repo.upsert_memory("u1", "user", "preference", "次要偏好",
                       vec=json.dumps([1.0, 0.0]), importance=1)
    hits = repo.search_memories("u1", "user", [1.0, 0.0], limit=5, now=now)
    assert hits[0]["content"] == "重要偏好"  # importance 高排前
