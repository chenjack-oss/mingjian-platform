# -*- coding: utf-8 -*-
"""部门树（departments）单测：组织内 CRUD / 移动子树路径 / 删除约束 / 成员归部门 / 审计。"""
from tests.frontend_utils import frontend_source
from pathlib import Path

import pytest


@pytest.fixture(autouse=True)
def _env(tmp_path, monkeypatch):
    db_file = tmp_path / "test_departments.db"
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


def _user(client, name, role="employee"):
    r = client.post("/v1/users", headers=HDR, json={"name": name, "role": role})
    assert r.status_code == 200, r.text
    d = r.json()
    return d["user"]["id"], {"Authorization": "Bearer " + d["api_key"]}


def _org(client, owner_h):
    r = client.post("/v1/orgs", headers=owner_h, json={"name": "测试组织"})
    assert r.status_code == 200, r.text
    return r.json()["org"]["id"]


def test_department_tree_crud_and_permissions():
    from fastapi.testclient import TestClient
    from src.api.server import app

    with TestClient(app) as client:
        owner_id, owner_h = _user(client, "owner")
        member_id, member_h = _user(client, "member")
        _, outsider_h = _user(client, "outsider")
        org_id = _org(client, owner_h)
        assert client.post(f"/v1/orgs/{org_id}/members", headers=owner_h,
                           json={"user_id": member_id, "role": "member"}).status_code == 200

        # 非成员读 403；成员读 OK 但不能写；owner 可写
        assert client.get(f"/v1/orgs/{org_id}/departments", headers=outsider_h).status_code == 403
        assert client.get(f"/v1/orgs/{org_id}/departments", headers=member_h).status_code == 200
        assert client.post(f"/v1/orgs/{org_id}/departments", headers=member_h,
                           json={"name": "越权部门"}).status_code == 403

        r1 = client.post(f"/v1/orgs/{org_id}/departments", headers=owner_h,
                         json={"name": "技术部"})
        assert r1.status_code == 200, r1.text
        root = r1.json()["department"]
        assert root["id"].startswith("d_")
        assert root["parent_id"] is None
        assert root["path"] == f"/{root['id']}/"
        assert root["member_count"] == 0

        r2 = client.post(f"/v1/orgs/{org_id}/departments", headers=owner_h,
                         json={"name": "算法组", "parent_id": root["id"]})
        assert r2.status_code == 200
        child = r2.json()["department"]
        assert child["path"] == f"/{root['id']}/{child['id']}/"

        lst = client.get(f"/v1/orgs/{org_id}/departments", headers=owner_h).json()
        assert lst["count"] == 2
        assert [x["name"] for x in lst["departments"]] == ["技术部", "算法组"]

        # 不存在的父部门 → 404；空名 → 422（pydantic min_length）
        assert client.post(f"/v1/orgs/{org_id}/departments", headers=owner_h,
                           json={"name": "x", "parent_id": "d_missing"}).status_code == 404
        assert client.post(f"/v1/orgs/{org_id}/departments", headers=owner_h,
                           json={"name": ""}).status_code in (400, 422)


def test_department_rename_move_and_cycle_guard():
    from fastapi.testclient import TestClient
    from src.api.server import app
    from src.db import repo

    with TestClient(app) as client:
        _, owner_h = _user(client, "owner")
        org_id = _org(client, owner_h)
        a = client.post(f"/v1/orgs/{org_id}/departments", headers=owner_h,
                        json={"name": "技术部"}).json()["department"]
        b = client.post(f"/v1/orgs/{org_id}/departments", headers=owner_h,
                        json={"name": "算法组", "parent_id": a["id"]}).json()["department"]
        c = client.post(f"/v1/orgs/{org_id}/departments", headers=owner_h,
                        json={"name": "模型小组", "parent_id": b["id"]}).json()["department"]
        d = client.post(f"/v1/orgs/{org_id}/departments", headers=owner_h,
                        json={"name": "业务部"}).json()["department"]

        # 改名
        r = client.patch(f"/v1/orgs/{org_id}/departments/{b['id']}", headers=owner_h,
                         json={"name": "算法与模型组"})
        assert r.status_code == 200 and r.json()["department"]["name"] == "算法与模型组"

        # 把 b 连同子树移到 d 下：b 与 c 的 path 都要重写
        r = client.patch(f"/v1/orgs/{org_id}/departments/{b['id']}", headers=owner_h,
                         json={"parent_id": d["id"]})
        assert r.status_code == 200, r.text
        moved_b = r.json()["department"]
        assert moved_b["parent_id"] == d["id"]
        assert moved_b["path"] == f"/{d['id']}/{b['id']}/"
        depts = {x["id"]: x for x in repo.list_departments(org_id)}
        assert depts[c["id"]]["path"] == f"/{d['id']}/{b['id']}/{c['id']}/"

        # 不能移到自己的子孙下 / 自己下面
        r_bad1 = client.patch(f"/v1/orgs/{org_id}/departments/{b['id']}", headers=owner_h,
                              json={"parent_id": c["id"]})
        assert r_bad1.status_code == 400
        r_bad2 = client.patch(f"/v1/orgs/{org_id}/departments/{b['id']}", headers=owner_h,
                              json={"parent_id": b["id"]})
        assert r_bad2.status_code == 400

        # 移到顶级（显式 null）→ path 变为 /b/
        r_top = client.patch(f"/v1/orgs/{org_id}/departments/{b['id']}", headers=owner_h,
                             json={"parent_id": None})
        assert r_top.status_code == 200
        assert r_top.json()["department"]["path"] == f"/{b['id']}/"
        assert r_top.json()["department"]["parent_id"] is None

        # 空 body → 400；不存在 → 404
        assert client.patch(f"/v1/orgs/{org_id}/departments/{b['id']}", headers=owner_h,
                            json={}).status_code == 400
        assert client.patch(f"/v1/orgs/{org_id}/departments/d_missing", headers=owner_h,
                            json={"name": "x"}).status_code == 404

        # 审计留痕
        acts = [x["action"] for x in repo.list_audit(limit=50)]
        assert acts.count("dept_create") >= 4
        assert acts.count("dept_update") >= 3


def test_department_delete_guards_and_member_assignment():
    from fastapi.testclient import TestClient
    from src.api.server import app
    from src.db import repo

    with TestClient(app) as client:
        owner_id, owner_h = _user(client, "owner")
        member_id, _ = _user(client, "member")
        _, outsider_h = _user(client, "outsider")
        org_id = _org(client, owner_h)
        client.post(f"/v1/orgs/{org_id}/members", headers=owner_h,
                    json={"user_id": member_id, "role": "member"})

        root = client.post(f"/v1/orgs/{org_id}/departments", headers=owner_h,
                           json={"name": "技术部"}).json()["department"]
        child = client.post(f"/v1/orgs/{org_id}/departments", headers=owner_h,
                            json={"name": "算法组", "parent_id": root["id"]}).json()["department"]

        # 有子部门不能删
        r_kid = client.delete(f"/v1/orgs/{org_id}/departments/{root['id']}", headers=owner_h)
        assert r_kid.status_code == 400 and "子部门" in r_kid.json()["detail"]

        # 分配非组织成员 → 403
        r_out = client.post(f"/v1/orgs/{org_id}/departments/{child['id']}/members",
                            headers=owner_h, json={"user_id": "u_nope"})
        assert r_out.status_code == 403

        # 分配组织成员 → users.dept_id 更新，计数变 1，审计留痕
        r_asg = client.post(f"/v1/orgs/{org_id}/departments/{child['id']}/members",
                            headers=owner_h, json={"user_id": member_id})
        assert r_asg.status_code == 200, r_asg.text
        assert repo.get_user_by_id(member_id)["dept_id"] == child["id"]
        lst = client.get(f"/v1/orgs/{org_id}/departments", headers=owner_h).json()["departments"]
        assert {x["id"]: x["member_count"] for x in lst}[child["id"]] == 1
        assert [x["action"] for x in repo.list_audit(limit=50)].count("dept_assign_member") == 1

        # 有成员不能删
        r_mem = client.delete(f"/v1/orgs/{org_id}/departments/{child['id']}", headers=owner_h)
        assert r_mem.status_code == 400 and "用户" in r_mem.json()["detail"]

        # 移出成员 → dept_id 清空；再删子部门成功；最后删根部门成功
        r_rm = client.delete(f"/v1/orgs/{org_id}/departments/{child['id']}/members/{member_id}",
                             headers=owner_h)
        assert r_rm.status_code == 200
        assert repo.get_user_by_id(member_id)["dept_id"] is None
        assert client.delete(f"/v1/orgs/{org_id}/departments/{child['id']}",
                             headers=owner_h).status_code == 200
        assert client.delete(f"/v1/orgs/{org_id}/departments/{root['id']}",
                             headers=owner_h).status_code == 200
        assert repo.list_departments(org_id) == []
        assert client.delete(f"/v1/orgs/{org_id}/departments/{root['id']}",
                             headers=owner_h).status_code == 404
        # 移除一个不在该部门的成员 → 400
        r_rm2 = client.delete(f"/v1/orgs/{org_id}/departments/{root['id']}/members/{member_id}",
                              headers=owner_h)
        assert r_rm2.status_code == 404


def test_org_delete_cascades_departments_and_ui_contract():
    from fastapi.testclient import TestClient
    from src.api.server import app
    from src.db import repo

    with TestClient(app) as client:
        _, owner_h = _user(client, "owner")
        org_id = _org(client, owner_h)
        client.post(f"/v1/orgs/{org_id}/departments", headers=owner_h, json={"name": "临时部门"})
        assert len(repo.list_departments(org_id)) == 1
        assert client.delete(f"/v1/orgs/{org_id}", headers=owner_h).status_code == 200
        assert repo.list_departments(org_id) == []

    html = frontend_source()
    for needle in ("orgDepts", "orgDeptCreate", "orgAssignBtn", "orgLoadDepts", "dept_create"):
        assert needle in html, f"组织页缺少部门管理契约 {needle}"
