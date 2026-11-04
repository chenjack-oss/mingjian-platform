# -*- coding: utf-8 -*-
"""M4 实体提取 + 实体链接 + 检索加分验证。"""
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


def test_upsert_entity去重():
    from src.db import repo
    a = repo.upsert_entity("u1", "掌柜问数", "project")
    b = repo.upsert_entity("u1", "掌柜问数", "project")
    assert a == b  # 同 owner 同 name 去重


def test_upsert_entity多租户隔离():
    from src.db import repo
    a = repo.upsert_entity("u1", "LangGraph")
    b = repo.upsert_entity("u2", "LangGraph")
    assert a != b  # 不同 owner 不同实体


def test_link_memory_entity幂等():
    from src.db import repo
    mid = repo.upsert_memory("u1", "user", "fact", "用了LangGraph")
    eid = repo.upsert_entity("u1", "LangGraph")
    repo.link_memory_entity(mid, eid)
    repo.link_memory_entity(mid, eid)  # 重复关联不报错（联合主键）
    names = repo.get_memory_entity_names([mid])
    assert names[mid] == ["LangGraph"]


def test_get_memory_entity_names批量():
    from src.db import repo
    m1 = repo.upsert_memory("u1", "user", "fact", "掌柜问数")
    m2 = repo.upsert_memory("u1", "user", "fact", "掌柜智库")
    e1 = repo.upsert_entity("u1", "掌柜问数", "project")
    e2 = repo.upsert_entity("u1", "掌柜智库", "project")
    repo.link_memory_entity(m1, e1)
    repo.link_memory_entity(m2, e2)
    names = repo.get_memory_entity_names([m1, m2])
    assert names[m1] == ["掌柜问数"]
    assert names[m2] == ["掌柜智库"]


def test_entity_boost():
    from src.db.repo import _entity_boost
    assert _entity_boost("掌柜问数的进度", ["掌柜问数"]) == pytest.approx(0.1)
    assert _entity_boost("随便问", ["掌柜问数"]) == 0.0
    assert _entity_boost("掌柜问数 掌柜智库", ["掌柜问数", "掌柜智库"]) == pytest.approx(0.2)  # 封顶
    assert _entity_boost("", ["掌柜问数"]) == 0.0


def test_search实体命中加分():
    from src.db import repo
    # 两条记忆 dense/sparse 相同，只有实体区分
    m1 = repo.upsert_memory("u1", "user", "fact", "用户在掌柜问数项目",
                            vec=json.dumps([1.0, 0.0]),
                            sparse_vec=json.dumps({"掌柜": 1.0, "问数": 1.0}))
    m2 = repo.upsert_memory("u1", "user", "fact", "用户在掌柜智库项目",
                            vec=json.dumps([1.0, 0.0]),
                            sparse_vec=json.dumps({"掌柜": 1.0, "智库": 1.0}))
    e1 = repo.upsert_entity("u1", "掌柜问数", "project")
    e2 = repo.upsert_entity("u1", "掌柜智库", "project")
    repo.link_memory_entity(m1, e1)
    repo.link_memory_entity(m2, e2)

    # query 明确问「掌柜问数」，实体命中让 m1 排前
    hits = repo.search_memories("u1", "user", [1.0, 0.0],
                                query="掌柜问数的进度", limit=5)
    assert hits[0]["id"] == m1
    assert hits[0]["_ent"] > hits[1]["_ent"]
