# -*- coding: utf-8 -*-
"""F4 回归：ReBAC 缓存主动失效（invalidate_chain）+ 变更服务调用点。

背景：`rebac_cache.invalidate()` 原来全仓无调用点 —— 关系/归属变更后靠 TTL 300s 兜底。
修复：新增 invalidate_chain（清本人+祖先管理者），并在移除成员/调部门/改用户鉴权字段时调用。
"""
import pytest


@pytest.fixture(autouse=True)
def _env(tmp_path, monkeypatch):
    db_file = tmp_path / "test_rebac_inv.db"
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


def _rel(sub, obj):
    from src.db import engine as db
    from src.db.engine import user_relations as ur
    db.execute(ur.insert().values(subject_id=sub, relation="reports_to", object_id=obj))


def test_invalidate_chain_clears_self_and_ancestors():
    """emp → mgr → dir：换/移除 emp 时，emp、mgr、dir 三份缓存都要失效。"""
    from src.authz import rebac_cache as rc
    from src.cache import redis_client as _redis

    deleted = []
    old = _redis.cache_delete
    _redis.cache_delete = lambda k: (deleted.append(k), True)[1]
    try:
        _rel("emp", "mgr")
        _rel("mgr", "dir")
        rc.invalidate_chain("emp")
    finally:
        _redis.cache_delete = old
    assert set(deleted) == {"mj:rebac:down:emp", "mj:rebac:down:mgr", "mj:rebac:down:dir"}


def test_invalidate_chain_cycle_is_safe():
    """脏数据成环（a→b→a）不得死循环；a、b 都清且只清一次。"""
    from src.authz import rebac_cache as rc
    from src.cache import redis_client as _redis

    deleted = []
    old = _redis.cache_delete
    _redis.cache_delete = lambda k: (deleted.append(k), True)[1]
    try:
        _rel("a", "b")
        _rel("b", "a")
        rc.invalidate_chain("a")
    finally:
        _redis.cache_delete = old
    assert set(deleted) == {"mj:rebac:down:a", "mj:rebac:down:b"}
    assert len(deleted) == 2, "同一个 uid 不得重复清"


def test_remove_member_calls_invalidate_chain(monkeypatch):
    """移除组织成员 → 必须触发 invalidate_chain(member_id)。"""
    from src.authz import rebac_cache as rc
    from src.services import orgs_service

    called = []
    monkeypatch.setattr(rc, "invalidate_chain", lambda uid, max_depth=6: called.append(uid))
    monkeypatch.setattr(orgs_service, "_require_org_admin", lambda org_id, uid: None)
    monkeypatch.setattr(orgs_service.repo, "remove_member",
                        lambda org_id, member_id: {"dept_cleared": "", "apps_unbound": 0})
    monkeypatch.setattr(orgs_service.repo, "add_audit", lambda *a, **k: None)
    out = orgs_service.remove_member("org1", "u_member", "u_admin")
    assert out["status"] == "removed"
    assert called == ["u_member"]


def test_assign_department_member_calls_invalidate_chain(monkeypatch):
    """调部门（鉴权输入 dept_id 变更）→ 触发 invalidate_chain(member_id)。"""
    from src.authz import rebac_cache as rc
    from src.services import orgs_service

    called = []
    monkeypatch.setattr(rc, "invalidate_chain", lambda uid, max_depth=6: called.append(uid))
    monkeypatch.setattr(orgs_service, "_require_org_admin", lambda org_id, uid: None)
    monkeypatch.setattr(orgs_service.repo, "assign_user_department",
                        lambda org_id, dept_id, member_id: {"id": member_id, "name": "n",
                                                            "role": "employee", "status": "active",
                                                            "dept_id": dept_id,
                                                            "secret_clearance": 1})
    monkeypatch.setattr(orgs_service.repo, "add_audit", lambda *a, **k: None)
    orgs_service.assign_department_member("u_admin", "org1", "d1", "u_member")
    assert called == ["u_member"]


def test_update_user_invalidates_only_on_auth_field_change(monkeypatch):
    """改鉴权字段（role/dept/status/clearance）才失效缓存；只改 name 不触发。"""
    from src.authz import rebac_cache as rc
    from src.services import users_service

    base = {"id": "u1", "name": "old", "role": "employee", "status": "active",
            "dept_id": "d1", "secret_clearance": 1,
            "quota_messages_per_day": None, "quota_searches_per_day": None,
            "created_at": None, "updated_at": None}
    monkeypatch.setattr(users_service.repo, "get_user_by_id", lambda uid: dict(base))
    monkeypatch.setattr(users_service.repo, "update_user",
                        lambda uid, fields: {**base, **fields})
    monkeypatch.setattr(users_service.repo, "add_audit", lambda *a, **k: None)
    # update_user 里最后会查唯一活跃管理员数（role/status 变更时）
    monkeypatch.setattr(users_service.repo, "count_active_admins", lambda: 5)

    called = []
    monkeypatch.setattr(rc, "invalidate_chain", lambda uid, max_depth=6: called.append(uid))

    users_service.update_user("u1", {"name": "new"})
    assert called == [], "只改 name 不应失效 ReBAC 缓存"

    users_service.update_user("u1", {"role": "manager"})
    assert called == ["u1"], "改 role 必须失效链路缓存"
