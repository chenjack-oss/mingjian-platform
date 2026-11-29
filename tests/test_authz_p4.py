# -*- coding: utf-8 -*-
"""P4 ReBAC 缓存：下级集合 BFS + 缓存命中 + 主动失效 + Redis 不可用回退。"""
import pytest


@pytest.fixture(autouse=True)
def _env(tmp_path, monkeypatch):
    db_file = tmp_path / "test_p4.db"
    monkeypatch.setenv("MJ_DB_URL", f"sqlite:///{db_file}")
    from src import config as _cfg
    monkeypatch.setattr(_cfg.settings, "db_url", f"sqlite:///{db_file}")
    from src.db import engine as dbeng
    dbeng._engine = None
    dbeng._initialized = False
    dbeng.init_db()
    # 默认隔离 Redis（不可用）→ 验证「回退实时查」不降级功能
    from src.cache import redis_client as rc
    monkeypatch.setattr(rc, "cache_get", lambda key: None)
    monkeypatch.setattr(rc, "cache_set", lambda key, val, ttl=None: True)
    monkeypatch.setattr(rc, "cache_delete", lambda key: True)
    yield
    dbeng._engine = None
    dbeng._initialized = False


def _rel(sub, obj):
    from src.db import engine as db
    from src.db.engine import user_relations as ur
    db.execute(ur.insert().values(subject_id=sub, relation="reports_to", object_id=obj))


def test_下级集合BFS多级():
    from src.authz.rebac_cache import downstream_ids
    # dir ← mgr ← emp
    _rel("mgr", "dir")
    _rel("emp", "mgr")
    assert downstream_ids("dir") == {"mgr", "emp"}
    assert downstream_ids("mgr") == {"emp"}
    assert downstream_ids("emp") == set()


def test_缓存命中后不再重复计算(monkeypatch):
    from src.authz.rebac_cache import downstream_ids
    from src.cache import redis_client as rc
    _rel("emp", "mgr")
    store = {}
    calls = {"set": 0}
    monkeypatch.setattr(rc, "cache_get", lambda k: store.get(k))

    def _set(k, v, ttl=None):
        calls["set"] += 1
        store[k] = v
        return True

    monkeypatch.setattr(rc, "cache_set", _set)

    assert downstream_ids("mgr") == {"emp"}
    assert calls["set"] == 1          # 首次：BFS + 回填
    assert downstream_ids("mgr") == {"emp"}
    assert calls["set"] == 1          # 二次：命中缓存，不再回填


def test_invalidate清缓存(monkeypatch):
    from src.authz.rebac_cache import downstream_ids, invalidate
    from src.cache import redis_client as rc
    _rel("emp", "mgr")
    store = {}
    monkeypatch.setattr(rc, "cache_get", lambda k: store.get(k))
    monkeypatch.setattr(rc, "cache_set", lambda k, v, ttl=None: store.__setitem__(k, v) or True)
    monkeypatch.setattr(rc, "cache_delete", lambda k: store.pop(k, None) is not None)

    downstream_ids("mgr")
    assert store                      # 已回填
    invalidate("mgr")
    assert store == {}                # 主动失效后清空


def test_Redis不可用仍能正确判定():
    from src.authz import is_manager_of
    _rel("emp", "mgr")
    # cache_get 恒 None（Redis 不可用）→ 回退实时 BFS，判定仍正确
    assert is_manager_of("mgr", "emp") is True
    assert is_manager_of("emp", "mgr") is False


def test_成环数据不死循环():
    from src.authz.rebac_cache import downstream_ids
    _rel("a", "b")
    _rel("b", "a")
    ids = downstream_ids("x")         # 无关用户，不应挂死
    assert ids == set()
