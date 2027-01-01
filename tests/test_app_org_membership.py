# -*- coding: utf-8 -*-
"""应用绑定组织与 owner 成员关系一致性回归（2027-01-01 审查，第五十八轮）。

审查发现（源码核实 + 实测复现）：
  1. `apps_service.create_app` / `update_app` 只校验组织存在，不校验应用 owner 是否为
     该组织成员 → 非成员的应用也可以绑定到组织；应用 Key 请求走 `resolve_tenant` 的
     `app_org_id` 分支直接进入该组织租户上下文（跳过成员校验），消耗组织共享配额池
     并把 usage 记到组织账本（跨租户白嫖）。
  2. `repo.remove_member` 移出成员时不处理「该成员是组织归属应用 owner」的情况 →
     离组织者的应用仍绑定组织，应用 Key 继续自动进入组织租户上下文（权限/配额残留），
     与 `delete_org` 解绑应用的口径不一致。
  3. `resolve_tenant` 的 `app_org_id` 分支完全信任 `apps.org_id`：历史已存在的脏绑定
     （owner 非组织成员）仍能进入组织租户上下文，读侧缺防御。
"""
import pytest


@pytest.fixture(autouse=True)
def _env(tmp_path, monkeypatch):
    db_file = tmp_path / "test_app_org_membership.db"
    storage = tmp_path / "files"
    monkeypatch.setenv("MJ_DB_URL", f"sqlite:///{db_file}")
    monkeypatch.setenv("MJ_STORAGE_ROOT", str(storage))
    from src import config as _cfg
    s = _cfg.settings
    monkeypatch.setattr(s, "db_url", f"sqlite:///{db_file}")
    monkeypatch.setattr(s, "storage_root", str(storage))
    monkeypatch.setattr(s, "admin_token", "adm-test-token")
    monkeypatch.setattr(s, "cache_enabled", False)
    monkeypatch.setattr(s, "rate_enabled", False)
    monkeypatch.setattr(s, "allow_anonymous", False)
    from src.db import engine as dbeng
    dbeng._engine = None
    dbeng._initialized = False
    dbeng.init_db()
    yield
    dbeng._engine = None
    dbeng._initialized = False


HDR = {"X-Admin-Token": "adm-test-token"}


def _user(client, name, role="employee"):
    r = client.post("/v1/users", headers=HDR, json={"name": name, "role": role})
    assert r.status_code == 200, r.text
    d = r.json()
    return d["user"]["id"], {"Authorization": "Bearer " + d["api_key"]}


def _org(client, owner_h, name="测试组织"):
    r = client.post("/v1/orgs", headers=owner_h, json={"name": name})
    assert r.status_code == 200, r.text
    return r.json()["org"]["id"]


def _add_member(client, org_id, owner_h, uid, role="member"):
    r = client.post(f"/v1/orgs/{org_id}/members", headers=owner_h,
                    json={"user_id": uid, "role": role})
    assert r.status_code == 200, r.text


def test_create_app_rejects_non_member_owner_with_org():
    """非组织成员不能把自己的应用绑定到该组织：400 不落库不写审计；加入组织后可绑定。"""
    from fastapi.testclient import TestClient
    from src.api.server import app
    from src.db import repo

    with TestClient(app, raise_server_exceptions=False) as client:
        owner_id, owner_h = _user(client, "org-owner")
        other_id, _ = _user(client, "outsider")
        oid = _org(client, owner_h, "租户A")

        r = client.post("/v1/apps", headers=HDR, json={
            "name": "越权应用", "owner_id": other_id, "org_id": oid})
        assert r.status_code == 400, r.text
        assert "组织成员" in r.json()["detail"]
        assert len(repo.list_apps_by_org(oid)) == 0
        acts = {a["action"] for a in repo.list_audit(limit=200)}
        assert "app_create" not in acts

        # 不绑组织（个人应用）仍可创建
        r2 = client.post("/v1/apps", headers=HDR, json={
            "name": "个人应用", "owner_id": other_id})
        assert r2.status_code == 200, r2.text
        assert r2.json()["app"]["org_id"] is None

        # 加入组织后即可绑定
        _add_member(client, oid, owner_h, other_id)
        r3 = client.post("/v1/apps", headers=HDR, json={
            "name": "组织应用", "owner_id": other_id, "org_id": oid})
        assert r3.status_code == 200, r3.text
        assert r3.json()["app"]["org_id"] == oid
        assert len(repo.list_apps_by_org(oid)) == 1
        _ = owner_id


def test_update_app_rejects_binding_org_owner_not_member():
    """PATCH 把应用改绑到 owner 非成员的组织：400 不改库不写审计；解绑（空串）始终允许。"""
    from fastapi.testclient import TestClient
    from src.api.server import app
    from src.db import repo

    with TestClient(app, raise_server_exceptions=False) as client:
        owner_id, owner_h = _user(client, "org-owner")
        other_id, _ = _user(client, "outsider")
        oid = _org(client, owner_h, "租户A")

        r = client.post("/v1/apps", headers=HDR, json={
            "name": "个人应用", "owner_id": other_id})
        app_id = r.json()["app"]["id"]

        r2 = client.patch(f"/v1/apps/{app_id}", headers=HDR, json={"org_id": oid})
        assert r2.status_code == 400, r2.text
        assert "组织成员" in r2.json()["detail"]
        assert repo.get_app(app_id)["org_id"] is None
        acts = {a["action"] for a in repo.list_audit(limit=200)}
        assert "app_update" not in acts

        _add_member(client, oid, owner_h, other_id)
        r3 = client.patch(f"/v1/apps/{app_id}", headers=HDR, json={"org_id": oid})
        assert r3.status_code == 200, r3.text
        assert r3.json()["app"]["org_id"] == oid

        # 解绑为个人应用（空串）不影响
        r4 = client.patch(f"/v1/apps/{app_id}", headers=HDR, json={"org_id": ""})
        assert r4.status_code == 200, r4.text
        assert r4.json()["app"]["org_id"] is None
        _ = owner_id


def test_remove_member_unbinds_owner_apps_and_clears_tenant():
    """移出成员时解绑其在该组织下的应用，应用 Key 不再进入组织租户上下文。"""
    from fastapi.testclient import TestClient
    from src.api.server import app
    from src.db import repo

    with TestClient(app, raise_server_exceptions=False) as client:
        owner_id, owner_h = _user(client, "org-owner")
        mem_id, mem_h = _user(client, "member")
        oid = _org(client, owner_h, "租户A")
        _add_member(client, oid, owner_h, mem_id, role="admin")

        r = client.post("/v1/apps", headers=HDR, json={
            "name": "成员应用", "owner_id": mem_id, "org_id": oid})
        assert r.status_code == 200, r.text
        app_id = r.json()["app"]["id"]
        kr = client.post(f"/v1/apps/{app_id}/keys", headers=HDR, json={"label": "k"})
        assert kr.status_code == 200, kr.text
        plain = kr.json()["api_key"]
        ah = {"X-API-Key": plain}

        from src.api.tenant import resolve_tenant
        tenant_before = resolve_tenant(mem_id, None, oid)
        assert tenant_before["org_id"] == oid and tenant_before["role"] == "app"

        # 移出成员 → 解绑其应用
        rm = client.delete(f"/v1/orgs/{oid}/members/{mem_id}", headers=owner_h)
        assert rm.status_code == 200, rm.text
        body = rm.json()
        assert body["apps_unbound"] == 1, body
        assert repo.get_app(app_id)["org_id"] is None
        assert repo.get_membership(oid, mem_id) is None

        # 应用 Key 仍可用，但回落个人工作区，不再进入组织租户上下文
        tenant_after = resolve_tenant(mem_id, None, repo.get_app(app_id)["org_id"] or "")
        assert tenant_after["org_id"] == "" and tenant_after["role"] == ""
        sid = client.post("/v1/sessions", headers=ah, json={}).json()["session"]["id"]
        assert sid
        u = client.get("/v1/usage", headers=ah).json()
        assert not u["quota"].get("org"), u["quota"]

        # 审计记录 apps_unbound
        rows = [a for a in repo.list_audit(limit=200) if a["action"] == "org_remove_member"]
        assert rows and "apps_unbound=1" in (rows[0].get("detail") or "")
        _ = mem_h


def test_resolve_tenant_ignores_stale_app_binding_of_non_member():
    """历史脏绑定（owner 非成员）读侧防御：不进入组织租户上下文，不消耗组织池。"""
    from src.db import repo
    from src.api.tenant import resolve_tenant

    from fastapi.testclient import TestClient
    from src.api.server import app

    with TestClient(app, raise_server_exceptions=False) as client:
        owner_id, owner_h = _user(client, "org-owner")
        other_id, _ = _user(client, "outsider")
        oid = _org(client, owner_h, "租户A")
        r = client.post("/v1/apps", headers=HDR, json={
            "name": "个人应用", "owner_id": other_id})
        app_id = r.json()["app"]["id"]
        # 绕过服务层直接制造历史脏绑定
        repo.update_app(app_id, {"org_id": oid})
        assert repo.get_app(app_id)["org_id"] == oid

        t = resolve_tenant(other_id, None, oid)
        assert t["org_id"] == "" and t["role"] == ""
        # 组织创建者（成员）绑定同一组织仍正常进入
        t2 = resolve_tenant(owner_id, None, oid)
        assert t2["org_id"] == oid and t2["role"] == "app"

        # 应用 Key 请求不把用量记进组织账本
        kr = client.post(f"/v1/apps/{app_id}/keys", headers=HDR, json={"label": "k"})
        plain = kr.json()["api_key"]
        ah = {"X-API-Key": plain}
        sid = client.post("/v1/sessions", headers=ah, json={}).json()["session"]["id"]
        u = client.get("/v1/usage", headers=ah).json()
        assert not u["quota"].get("org"), u["quota"]
        assert sid
        _ = owner_h
