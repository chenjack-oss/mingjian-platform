# -*- coding: utf-8 -*-
"""用户生命周期管理单测：角色/部门/密级/启用停用 + 审计 + 最后一个管理员保护。"""
from tests.frontend_utils import frontend_source
from pathlib import Path

import pytest


@pytest.fixture(autouse=True)
def _env(tmp_path, monkeypatch):
    db_file = tmp_path / "test_user_lifecycle.db"
    storage = tmp_path / "files"
    monkeypatch.setenv("MJ_DB_URL", f"sqlite:///{db_file}")
    monkeypatch.setenv("MJ_STORAGE_ROOT", str(storage))
    from src import config as _cfg
    monkeypatch.setattr(_cfg.settings, "db_url", f"sqlite:///{db_file}")
    monkeypatch.setattr(_cfg.settings, "storage_root", str(storage))
    monkeypatch.setattr(_cfg.settings, "admin_token", "adm-test-token")
    monkeypatch.setattr(_cfg.settings, "cache_enabled", False)
    monkeypatch.setattr(_cfg.settings, "rate_enabled", False)
    from src.db import engine as dbeng
    dbeng._engine = None
    dbeng._initialized = False
    dbeng.init_db()
    yield
    dbeng._engine = None
    dbeng._initialized = False


HDR = {"X-Admin-Token": "adm-test-token"}


def _create(client, name="员工甲", role="employee"):
    r = client.post("/v1/users", headers=HDR, json={"name": name, "role": role})
    assert r.status_code == 200, r.text
    return r.json()


def test_patch_user_fields_and_audit():
    from fastapi.testclient import TestClient
    from src.api.server import app
    from src.db import repo

    with TestClient(app) as client:
        created = _create(client)
        uid, key = created["user"]["id"], created["api_key"]

        # 无令牌 / 错令牌拒绝
        assert client.patch(f"/v1/users/{uid}", json={"role": "manager"}).status_code in (401, 403)
        assert client.patch(f"/v1/users/{uid}", headers={"X-Admin-Token": "bad"},
                            json={"role": "manager"}).status_code in (401, 403)

        # 正常更新：角色 / 部门 / 密级 / 姓名
        r = client.patch(f"/v1/users/{uid}", headers=HDR, json={
            "name": "新名字", "role": "manager", "dept_id": "d_ai",
            "secret_clearance": 3})
        assert r.status_code == 200, r.text
        d = r.json()
        assert d["user"]["name"] == "新名字"
        assert d["user"]["role"] == "manager"
        assert d["user"]["dept_id"] == "d_ai"
        assert d["user"]["secret_clearance"] == 3
        assert set(d["changed"].keys()) == {"name", "role", "dept_id", "secret_clearance"}
        assert "api_key_hash" not in d["user"] and "prev_key_hash" not in d["user"]

        # 列表已反映
        users = client.get("/v1/users", headers=HDR).json()["users"]
        u = [x for x in users if x["id"] == uid][0]
        assert u["role"] == "manager" and u["dept_id"] == "d_ai" and u["secret_clearance"] == 3

        # 审计留痕
        rows = repo.list_audit(user_id=uid, action="user_update")
        assert len(rows) == 1
        assert "role:employee->manager" in (rows[0]["detail"] or "")
        assert "by=admin" in (rows[0]["detail"] or "")

        # 重复提交同样值：不报错、changed 为空、不再写审计
        r2 = client.patch(f"/v1/users/{uid}", headers=HDR, json={"role": "manager"})
        assert r2.status_code == 200 and r2.json()["changed"] == {}
        assert len(repo.list_audit(user_id=uid, action="user_update")) == 1

        # 清空部门（显式 null）与恢复密级
        r3 = client.patch(f"/v1/users/{uid}", headers=HDR, json={"dept_id": None})
        assert r3.status_code == 200 and r3.json()["user"]["dept_id"] is None

        # 空 body / 非法值 → 400
        assert client.patch(f"/v1/users/{uid}", headers=HDR, json={}).status_code == 400
        assert client.patch(f"/v1/users/{uid}", headers=HDR,
                            json={"role": "root"}).status_code == 400
        assert client.patch(f"/v1/users/{uid}", headers=HDR,
                            json={"status": "banana"}).status_code == 400
        assert client.patch(f"/v1/users/{uid}", headers=HDR,
                            json={"secret_clearance": 9}).status_code == 400
        assert client.patch(f"/v1/users/{uid}", headers=HDR,
                            json={"secret_clearance": 0}).status_code == 400
        assert client.patch(f"/v1/users/{uid}", headers=HDR,
                            json={"name": "   "}).status_code == 400

        # 不存在的用户 → 404
        assert client.patch("/v1/users/u_missing", headers=HDR,
                            json={"role": "employee"}).status_code == 404

        # 原 key 仍可用（没有轮换）
        assert client.get("/v1/me", headers={"Authorization": "Bearer " + key}).status_code == 200


def test_disable_user_invalidates_key_immediately():
    from fastapi.testclient import TestClient
    from src.api.server import app

    with TestClient(app) as client:
        created = _create(client, name="待停用")
        uid, key = created["user"]["id"], created["api_key"]
        me = {"Authorization": "Bearer " + key}
        assert client.get("/v1/me", headers=me).status_code == 200

        r = client.patch(f"/v1/users/{uid}", headers=HDR, json={"status": "disabled"})
        assert r.status_code == 200 and r.json()["user"]["status"] == "disabled"
        # 停用后所有 Key 立刻失效（get_user_by_key 只认 active）
        assert client.get("/v1/me", headers=me).status_code in (401, 403)

        # 重新启用后恢复
        client.patch(f"/v1/users/{uid}", headers=HDR, json={"status": "active"})
        assert client.get("/v1/me", headers=me).status_code == 200


def test_last_active_admin_protected():
    from fastapi.testclient import TestClient
    from src.api.server import app

    with TestClient(app) as client:
        a1 = _create(client, name="管理员1", role="admin")
        uid1 = a1["user"]["id"]
        # 唯一活跃管理员：停用 / 降级都拒绝
        r1 = client.patch(f"/v1/users/{uid1}", headers=HDR, json={"status": "disabled"})
        assert r1.status_code == 409 and "最后一个活跃管理员" in r1.json()["detail"]
        r2 = client.patch(f"/v1/users/{uid1}", headers=HDR, json={"role": "employee"})
        assert r2.status_code == 409

        # 有第二个活跃管理员后，允许停用第一个
        a2 = _create(client, name="管理员2", role="admin")
        r3 = client.patch(f"/v1/users/{uid1}", headers=HDR, json={"status": "disabled"})
        assert r3.status_code == 200

        # 其中一个管理员升/降级不再受影响前，仍不能把最后一个（a2）降级
        uid2 = a2["user"]["id"]
        r4 = client.patch(f"/v1/users/{uid2}", headers=HDR, json={"role": "manager"})
        assert r4.status_code == 409
        # 先把 a1 恢复为 active，再降级 a2 就可以
        client.patch(f"/v1/users/{uid1}", headers=HDR, json={"status": "active"})
        r5 = client.patch(f"/v1/users/{uid2}", headers=HDR, json={"role": "manager"})
        assert r5.status_code == 200


def test_rotate_key_audited_and_ui_contract():
    from fastapi.testclient import TestClient
    from src.api.server import app
    from src.db import repo

    with TestClient(app) as client:
        created = _create(client)
        uid = created["user"]["id"]
        r = client.post("/v1/users/rotate-key", headers=HDR, json={"user_id": uid})
        assert r.status_code == 200 and r.json()["api_key"].startswith("mj_")
        rows = repo.list_audit(user_id=uid, action="user_rotate_key")
        assert len(rows) == 1

    html = frontend_source()
    for needle in ("admUserEdit", "admSaveUser", "admToggleUser", "data-edit", "user_update"):
        assert needle in html, f"管理后台缺少 {needle}"

