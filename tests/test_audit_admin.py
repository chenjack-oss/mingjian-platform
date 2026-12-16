# -*- coding: utf-8 -*-
"""审计日志管理员全量视图单测：默认只看自己 / all=1 仅管理员 / action 过滤 / 前端契约。"""
from tests.frontend_utils import frontend_source
from pathlib import Path

import pytest


@pytest.fixture(autouse=True)
def _env(tmp_path, monkeypatch):
    db_file = tmp_path / "test_audit_admin.db"
    storage = tmp_path / "files"
    monkeypatch.setenv("MJ_DB_URL", f"sqlite:///{db_file}")
    monkeypatch.setenv("MJ_STORAGE_ROOT", str(storage))
    from src import config as _cfg
    monkeypatch.setattr(_cfg.settings, "db_url", f"sqlite:///{db_file}")
    monkeypatch.setattr(_cfg.settings, "storage_root", str(storage))
    monkeypatch.setattr(_cfg.settings, "cache_enabled", False)
    monkeypatch.setattr(_cfg.settings, "rate_enabled", False)
    monkeypatch.setattr(_cfg.settings, "allow_anonymous", False)
    from src.db import engine as dbeng
    dbeng._engine = None
    dbeng._initialized = False
    dbeng.init_db()
    yield
    dbeng._engine = None
    dbeng._initialized = False


def test_audit_scope_self_and_admin_all():
    from fastapi.testclient import TestClient
    from src.api.server import app
    from src.db import repo

    admin = repo.create_user("aud_admin", "admin")
    emp = repo.create_user("aud_emp", "employee")
    other = repo.create_user("aud_other", "manager")
    ha = {"X-API-Key": admin["api_key"]}
    he = {"X-API-Key": emp["api_key"]}

    repo.add_audit(admin["user"]["id"], "user_create", target="u_x", detail="by admin")
    repo.add_audit(emp["user"]["id"], "task_cancel", target="t_1")
    repo.add_audit(other["user"]["id"], "memory_delete", target="m_1")
    repo.add_audit(emp["user"]["id"], "org_create", target="o_1", detail="name=组")

    with TestClient(app) as client:
        # 普通用户默认只看到自己的（含 scope 字段）
        r = client.get("/v1/audit?limit=50", headers=he)
        assert r.status_code == 200
        d = r.json()
        assert d["scope"] == "self"
        assert d["count"] == 2
        assert {x["user_id"] for x in d["audit"]} == {emp["user"]["id"]}
        assert {x["action"] for x in d["audit"]} == {"task_cancel", "org_create"}

        # 普通用户显式 all=1 → 403，不能静默降级
        assert client.get("/v1/audit?all=1", headers=he).status_code == 403

        # 管理员不传 all 时仍默认只看自己（最小暴露，避免误看别人）
        ra = client.get("/v1/audit?limit=50", headers=ha).json()
        assert ra["scope"] == "self"
        assert ra["count"] == 1
        assert ra["audit"][0]["user_id"] == admin["user"]["id"]

        # 管理员 all=1 看到全部用户
        rall = client.get("/v1/audit?limit=50&all=1", headers=ha)
        assert rall.status_code == 200
        da = rall.json()
        assert da["scope"] == "all"
        assert da["count"] == 4
        assert {x["user_id"] for x in da["audit"]} == {
            admin["user"]["id"], emp["user"]["id"], other["user"]["id"]}

        # action 过滤 + all 组合
        rf = client.get("/v1/audit?limit=50&all=1&action=org_create", headers=ha).json()
        assert rf["count"] == 1 and rf["audit"][0]["target"] == "o_1"

        # 未认证
        assert client.get("/v1/audit").status_code == 401


def test_audit_frontend_admin_toggle_contract():
    html = frontend_source()
    assert 'id="auditAll"' in html and 'id="auditAllWrap"' in html
    assert "&all=1" in html and "d.scope === 'all'" in html
    assert "meRole === 'admin'" in html
    assert "仅我的操作" in html and "全部用户" in html
    assert "org_create:'创建组织'" in html and "org_remove_member:'移除组织成员'" in html
    # 管理员全量模式展示 user_id；所有动态字段转义
    assert "用户 '+esc(String(a.user_id))" in html
    assert "esc(AUDIT_LABEL[a.action]||a.action||'操作')" in html
