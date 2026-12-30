# -*- coding: utf-8 -*-
"""组织成员/部门归属一致性回归（2026-12-30 审查，第五十六轮）。

审查发现（源码核实 + 实测复现）：
  1. `DELETE /v1/orgs/{id}/members/{uid}` 只删 org_members 行，users.dept_id 原样保留：
     被移出组织的人仍满足 ABAC「同部门 + 密级」判定（can_access 仍放行部门文档）；
  2. 同一残留让部门 member_count 继续显示 1，`DELETE .../departments/{did}` 恒 400
     「仍有 1 名用户属于该部门」，部门被永久卡住无法删除；
  3. `DELETE /v1/orgs/{id}` 删部门行但不清 users.dept_id → 悬空部门引用（ABAC 残留 / 预算归属失真）。
"""
import pytest


@pytest.fixture(autouse=True)
def _env(tmp_path, monkeypatch):
    db_file = tmp_path / "test_dept_membership_cleanup.db"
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


def _org(client, owner_h, name="一致性组织"):
    r = client.post("/v1/orgs", headers=owner_h, json={"name": name})
    assert r.status_code == 200, r.text
    return r.json()["org"]["id"]


def test_remove_member_clears_dept_and_revokes_abac():
    """移出组织 → users.dept_id 清空、ABAC 不再放行部门文档、部门可正常删除、审计留痕。"""
    from fastapi.testclient import TestClient
    from src.api.server import app
    from src.db import repo
    from src.authz.authorizer import can_access

    with TestClient(app, raise_server_exceptions=False) as client:
        owner_id, oh = _user(client, "owner")
        mid, mh = _user(client, "member")
        oid = _org(client, oh)
        # 显式给成员部门密级上限 2（新建用户默认 secret_clearance=1，只能看公开文档）
        assert client.patch(f"/v1/users/{mid}", headers=HDR,
                            json={"secret_clearance": 2}).status_code == 200
        assert client.post(f"/v1/orgs/{oid}/members", headers=oh,
                           json={"user_id": mid, "role": "member"}).status_code == 200
        did = client.post(f"/v1/orgs/{oid}/departments", headers=oh,
                          json={"name": "技术部"}).json()["department"]["id"]
        assert client.post(f"/v1/orgs/{oid}/departments/{did}/members", headers=oh,
                           json={"user_id": mid}).status_code == 200
        doc = {"owner_id": "u_other", "dept_id": did, "secret_level": 2}
        assert can_access(repo.get_user_by_id(mid), doc) is True

        r = client.delete(f"/v1/orgs/{oid}/members/{mid}", headers=oh)
        assert r.status_code == 200, r.text
        assert r.json().get("dept_cleared") == did
        assert repo.get_user_by_id(mid)["dept_id"] is None
        # ABAC 权限随部门归属一并收回（employee 密级 2 仍不够公开之外的同部门放行）
        assert can_access(repo.get_user_by_id(mid), doc) is False
        # 部门不再被残留归属卡死，可正常删除
        rd = client.delete(f"/v1/orgs/{oid}/departments/{did}", headers=oh)
        assert rd.status_code == 200, rd.text
        # 审计 detail 记录被清空的部门
        rows = repo.list_audit(action="org_remove_member")
        assert rows and f"dept_cleared={did}" in rows[0]["detail"]


def test_remove_member_only_clears_dept_of_this_org():
    """同时属于两个组织：从 B 组织移除时不清 A 组织的部门归属；无部门时返回体不带 dept_cleared。"""
    from fastapi.testclient import TestClient
    from src.api.server import app
    from src.db import repo

    with TestClient(app, raise_server_exceptions=False) as client:
        _, oh = _user(client, "owner")
        mid, _ = _user(client, "multi")
        org_a = _org(client, oh, "组织A")
        org_b = _org(client, oh, "组织B")
        for oid in (org_a, org_b):
            assert client.post(f"/v1/orgs/{oid}/members", headers=oh,
                               json={"user_id": mid, "role": "member"}).status_code == 200
        dept_a = client.post(f"/v1/orgs/{org_a}/departments", headers=oh,
                             json={"name": "A部"}).json()["department"]["id"]
        assert client.post(f"/v1/orgs/{org_a}/departments/{dept_a}/members", headers=oh,
                           json={"user_id": mid}).status_code == 200

        # 从 B 组织移除（在 B 无部门）→ 不清 A 部归属
        r1 = client.delete(f"/v1/orgs/{org_b}/members/{mid}", headers=oh)
        assert r1.status_code == 200 and "dept_cleared" not in r1.json()
        assert repo.get_user_by_id(mid)["dept_id"] == dept_a

        # 从 A 组织移除 → 清 A 部归属
        r2 = client.delete(f"/v1/orgs/{org_a}/members/{mid}", headers=oh)
        assert r2.status_code == 200 and r2.json().get("dept_cleared") == dept_a
        assert repo.get_user_by_id(mid)["dept_id"] is None


def test_delete_org_clears_dept_id_no_dangling_reference():
    """删除组织：部门行被删的同时清空归属用户的 dept_id，不留悬空部门引用。"""
    from fastapi.testclient import TestClient
    from src.api.server import app
    from src.db import repo

    with TestClient(app, raise_server_exceptions=False) as client:
        owner_id, oh = _user(client, "owner")
        mid, _ = _user(client, "member")
        oid = _org(client, oh)
        client.post(f"/v1/orgs/{oid}/members", headers=oh,
                    json={"user_id": mid, "role": "member"})
        did = client.post(f"/v1/orgs/{oid}/departments", headers=oh,
                          json={"name": "临时部"}).json()["department"]["id"]
        client.post(f"/v1/orgs/{oid}/departments/{did}/members", headers=oh,
                    json={"user_id": mid})
        assert repo.get_user_by_id(mid)["dept_id"] == did

        assert client.delete(f"/v1/orgs/{oid}", headers=oh).status_code == 200
        assert repo.list_departments(oid) == []
        assert repo.get_department_by_id(did) is None
        assert repo.get_user_by_id(mid)["dept_id"] is None
        assert repo.get_user_by_id(owner_id)["dept_id"] is None


def test_dirty_dept_rows_ignored_by_count_and_cleaned_on_delete():
    """历史脏行（已非组织成员但仍带该部门 dept_id）：不计入成员数、不阻断删部门、删除时被清理。"""
    from fastapi.testclient import TestClient
    from src.api.server import app
    from src.db import engine as db
    from src.db import repo
    from src.db.engine import users

    with TestClient(app, raise_server_exceptions=False) as client:
        _, oh = _user(client, "owner")
        ghost_id, _ = _user(client, "ghost")
        real_id, _ = _user(client, "real")
        oid = _org(client, oh)
        client.post(f"/v1/orgs/{oid}/members", headers=oh,
                    json={"user_id": real_id, "role": "member"})
        did = client.post(f"/v1/orgs/{oid}/departments", headers=oh,
                          json={"name": "历史部"}).json()["department"]["id"]
        # real 是正式成员并归入部门；ghost 模拟第五十六轮前被移除但 dept_id 残留的脏数据
        client.post(f"/v1/orgs/{oid}/departments/{did}/members", headers=oh,
                    json={"user_id": real_id})
        db.execute(users.update().where(users.c.id == ghost_id).values(dept_id=did))

        # member_count 只算仍在组织内的 real（ghost 不计）
        lst = client.get(f"/v1/orgs/{oid}/departments", headers=oh).json()["departments"]
        assert {x["id"]: x["member_count"] for x in lst}[did] == 1
        assert repo.get_department(oid, did)["member_count"] == 1

        # 还有正式成员 → 仍拒绝删除
        assert client.delete(f"/v1/orgs/{oid}/departments/{did}", headers=oh).status_code == 400

        # 移除 real 后只剩 ghost 脏行 → 允许删除，且脏行 dept_id 被顺带清空
        assert client.delete(f"/v1/orgs/{oid}/members/{real_id}", headers=oh).status_code == 200
        assert client.delete(f"/v1/orgs/{oid}/departments/{did}", headers=oh).status_code == 200
        assert repo.get_user_by_id(ghost_id)["dept_id"] is None
