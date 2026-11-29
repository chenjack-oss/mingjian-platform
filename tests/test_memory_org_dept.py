# -*- coding: utf-8 -*-
"""P2 检索 AC 过滤：org 级记忆按部门隔离（三态 dept_id）。"""
import json

import pytest


@pytest.fixture(autouse=True)
def _env(tmp_path, monkeypatch):
    db_file = tmp_path / "test_org_dept.db"
    monkeypatch.setenv("MJ_DB_URL", f"sqlite:///{db_file}")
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
    v = json.dumps([1.0, 0.0])
    repo.upsert_memory("o1", "org", "fact", "本部门知识", dept_id="d_ai",
                       vec=v, sparse_vec=json.dumps({"a": 1.0}))
    repo.upsert_memory("o1", "org", "fact", "HR部门知识", dept_id="d_hr",
                       vec=v, sparse_vec=json.dumps({"b": 1.0}))
    repo.upsert_memory("o1", "org", "fact", "全组织公告",
                       vec=v, sparse_vec=json.dumps({"c": 1.0}))


def _search(dept_id):
    from src.db import repo
    hits = repo.search_memories("o1", "org", [1.0, 0.0],
                                query_sparse={"a": 1.0}, query="知识",
                                limit=10, dept_id=dept_id)
    return [h["content"] for h in hits]


def test_本部门用户看到本部门加全组织_看不到他部门():
    _seed()
    got = _search("d_ai")
    assert "本部门知识" in got
    assert "全组织公告" in got
    assert "HR部门知识" not in got          # 越权部门记忆不可见


def test_无部门用户只看到全组织():
    _seed()
    got = _search("")                       # 空串 = 无部门
    assert "全组织公告" in got
    assert "本部门知识" not in got
    assert "HR部门知识" not in got


def test_HR部门用户看到HR加全组织():
    _seed()
    got = _search("d_hr")
    assert "HR部门知识" in got
    assert "全组织公告" in got
    assert "本部门知识" not in got


def test_dept为None不过滤_向后兼容():
    _seed()
    got = _search(None)                     # None = 不过滤（内部/兼容调用）
    assert "本部门知识" in got
    assert "HR部门知识" in got
    assert "全组织公告" in got
