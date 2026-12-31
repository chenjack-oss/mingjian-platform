# -*- coding: utf-8 -*-
"""组织删除/归属一致性收口回归（2026-12-31 审查，第五十七轮）。

审查发现（源码核实 + 实测复现）：
  1. `repo.delete_org` 只删组织级记忆 / 部门 / 成员 / 组织行：
     - 绑定该组织的应用 `apps.org_id` 原样保留 → 删除后成悬空引用，应用列表仍显示
       已不存在的 org_id；应用 Key 请求走 `resolve_tenant` 时 `get_org_row` 查不到组织，
       静默退化为个人工作区（不再计入任何租户池）；
     - 该组织 `documents` 行原样保留 → 组织已删但文档仍可按 doc_id 被 ABAC 放行。
  2. `repo.assign_user_department` 对 `users.dept_id`（全局单列）直接覆盖，不检查
     用户当前部门是否属于**其他组织**：B 组织管理员可把同时属于 A/B 的成员分配到
     B 的部门，静默清掉他在 A 组织的部门归属（A 部门 member_count 掉为 0、ABAC
     部门切换），跨租户互相篡改。
  3. `orgs_service.update_department` 先校验预算字段再鉴权：非管理员/非成员传非法
     `budget_cny` 拿到 400（字段校验结果）而不是 403，与其余写接口「先鉴权」不一致。
"""
import pytest


@pytest.fixture(autouse=True)
def _env(tmp_path, monkeypatch):
    db_file = tmp_path / "test_org_binding_integrity.db"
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


def _app(client, name, owner_id, org_id):
    r = client.post("/v1/apps", headers=HDR, json={
        "name": name, "owner_id": owner_id, "org_id": org_id})
    assert r.status_code == 200, r.text
    return r.json()["app"]["id"]


def test_delete_org_unbinds_apps_and_cleans_documents():
    """删除组织：归属该组织的应用解绑（org_id 清空）且该组织文档一并清理，不误伤其他组织。"""
    from fastapi.testclient import TestClient
    from src.api.server import app
    from src.db import engine as dbeng
    from src.db import repo
    from src.db.engine import documents

    with TestClient(app, raise_server_exceptions=False) as client:
        owner_id, oh = _user(client, "owner")
        other_id, other_h = _user(client, "other-owner")
        oid = _org(client, oh, "被删组织")
        oid2 = _org(client, other_h, "保留组织")
        did = client.post(f"/v1/orgs/{oid}/departments", headers=oh,
                          json={"name": "技术部"}).json()["department"]["id"]
        app1 = _app(client, "组织应用A", owner_id, oid)
        app2 = _app(client, "组织应用B", other_id, oid2)
        personal = _app(client, "个人应用", owner_id, None)
        dbeng.execute(documents.insert().values(
            id="doc_org_a", org_id=oid, dept_id=did, secret_level=2,
            owner_id="u_other", title="组织内文档"))
        dbeng.execute(documents.insert().values(
            id="doc_org_b", org_id=oid2, dept_id=None, secret_level=2,
            owner_id="u_other", title="另一组织文档"))
        assert repo.get_app(app1)["org_id"] == oid

        r = client.delete(f"/v1/orgs/{oid}", headers=oh)
        assert r.status_code == 200, r.text
        body = r.json()
        assert body["status"] == "deleted"
        assert body.get("apps_unbound") == 1
        assert body.get("documents_removed") == 1

        # 绑定该组织的应用解绑，不再指向已删组织；其他组织/个人应用不受影响
        assert repo.get_app(app1)["org_id"] is None
        assert repo.get_app(app2)["org_id"] == oid2
        assert repo.get_app(personal)["org_id"] is None
        # 该组织文档清理，其他组织文档保留
        docs = {r["id"] for r in dbeng.fetch_all(documents.select())}
        assert "doc_org_a" not in docs and "doc_org_b" in docs
        # 审计 detail 记录解绑数量
        audits = [a for a in repo.list_audit(limit=200) if a["action"] == "org_delete"]
        assert audits and "apps_unbound=1" in (audits[0].get("detail") or "")


def test_assign_dept_rejects_cross_org_conflict():
    """同时属于两个组织的成员：B 组织不能把已在 A 组织部门里的成员抢走（409 不落库）。"""
    from fastapi.testclient import TestClient
    from src.api.server import app
    from src.db import repo
    from src.services import orgs_service

    with TestClient(app, raise_server_exceptions=False) as client:
        owner_a, ha = _user(client, "ownerA")
        owner_b, hb = _user(client, "ownerB")
        uid, _ = _user(client, "dual-member")
        oid_a = _org(client, ha, "组织A")
        oid_b = _org(client, hb, "组织B")
        assert client.post(f"/v1/orgs/{oid_a}/members", headers=ha,
                           json={"user_id": uid, "role": "member"}).status_code == 200
        assert client.post(f"/v1/orgs/{oid_b}/members", headers=hb,
                           json={"user_id": uid, "role": "member"}).status_code == 200
        da1 = client.post(f"/v1/orgs/{oid_a}/departments", headers=ha,
                          json={"name": "A一部"}).json()["department"]["id"]
        da2 = client.post(f"/v1/orgs/{oid_a}/departments", headers=ha,
                          json={"name": "A二部"}).json()["department"]["id"]
        db = client.post(f"/v1/orgs/{oid_b}/departments", headers=hb,
                         json={"name": "B部"}).json()["department"]["id"]

        # A 组织先分配成功
        r = client.post(f"/v1/orgs/{oid_a}/departments/{da1}/members", headers=ha,
                        json={"user_id": uid})
        assert r.status_code == 200 and repo.get_user_by_id(uid)["dept_id"] == da1

        # B 组织跨组织分配 → 409，不改 users.dept_id、不影响 A 的部门成员数
        r = client.post(f"/v1/orgs/{oid_b}/departments/{db}/members", headers=hb,
                        json={"user_id": uid})
        assert r.status_code == 409, r.text
        assert "其他组织" in r.json()["detail"]
        assert repo.get_user_by_id(uid)["dept_id"] == da1
        a_depts = {x["id"]: x["member_count"] for x in repo.list_departments(oid_a)}
        assert a_depts[da1] == 1 and a_depts[da2] == 0
        assert repo.get_department(oid_b, db)["member_count"] == 0
        # 失败不写 dept_assign_member 审计
        acts = [a for a in repo.list_audit(limit=200) if a["action"] == "dept_assign_member"]
        assert len(acts) == 1

        # repo 直调同样拒绝（跨组织冲突）
        with pytest.raises(repo.Conflict):
            repo.assign_user_department(oid_b, db, uid)
        assert repo.get_user_by_id(uid)["dept_id"] == da1

        # 同组织内换部门仍允许
        r = client.post(f"/v1/orgs/{oid_a}/departments/{da2}/members", headers=ha,
                        json={"user_id": uid})
        assert r.status_code == 200 and repo.get_user_by_id(uid)["dept_id"] == da2
        a_depts = {x["id"]: x["member_count"] for x in repo.list_departments(oid_a)}
        assert a_depts[da1] == 0 and a_depts[da2] == 1


def test_update_department_auth_precedes_validation():
    """部门 PATCH：先鉴权再校验字段——非管理员/非成员一律 403，不因非法字段变 400。"""
    from fastapi.testclient import TestClient
    from src.api.server import app
    from src.db import repo

    with TestClient(app, raise_server_exceptions=False) as client:
        _, oh = _user(client, "owner")
        mid, mh = _user(client, "member")
        _, outsider_h = _user(client, "outsider")
        oid = _org(client, oh)
        client.post(f"/v1/orgs/{oid}/members", headers=oh,
                    json={"user_id": mid, "role": "member"})
        did = client.post(f"/v1/orgs/{oid}/departments", headers=oh,
                          json={"name": "技术部"}).json()["department"]["id"]

        for h, payload in (
            (mh, {}),                                # 普通成员 + 空 patch → 403（此前 400）
            (mh, {"budget_action": "explode"}),      # 普通成员 + 非法动作 → 403（此前 400）
            (mh, {"budget_cny": -1}),                # 普通成员 + 越界预算 → 403（此前 400）
            (outsider_h, {"name": "x"}),             # 非成员 → 403
            (outsider_h, {"budget_tokens": -1}),
        ):
            r = client.patch(f"/v1/orgs/{oid}/departments/{did}", headers=h, json=payload)
            assert r.status_code == 403, (h is mh, payload, r.status_code, r.text)

        # 管理员仍按原口径：非法字段 400，空 patch 400，合法更新 200
        r = client.patch(f"/v1/orgs/{oid}/departments/{did}", headers=oh,
                         json={"budget_action": "explode"})
        assert r.status_code == 400
        r = client.patch(f"/v1/orgs/{oid}/departments/{did}", headers=oh,
                         json={"budget_cny": -1})
        assert r.status_code == 400
        r = client.patch(f"/v1/orgs/{oid}/departments/{did}", headers=oh, json={})
        assert r.status_code == 400
        assert repo.get_department(oid, did)["name"] == "技术部"
        r = client.patch(f"/v1/orgs/{oid}/departments/{did}", headers=oh,
                         json={"name": "平台部"})
        assert r.status_code == 200 and r.json()["department"]["name"] == "平台部"
