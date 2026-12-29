# -*- coding: utf-8 -*-
"""组织成员写接口边界回归（2026-12-29 审查，第五十五轮）。

审查发现（源码核实 + 实测复现）：
  1. `POST /v1/orgs/{id}/members` 重复添加同一成员：直撞 org_members(org_id,user_id)
     复合主键 IntegrityError，未捕获 → 500 Internal Server Error（应 409）；
  2. 不存在的 user_id：SQLite 不强制外键，接口 200「added」写入幽灵成员行
     （Postgres 下 FK violation → 500）；应 404「用户不存在」且不落库；
  3. user_id 无长度/空白校验（org_members.user_id 为 String(64)，Postgres 超长 DataError 500）。
"""
import pytest


@pytest.fixture(autouse=True)
def _env(tmp_path, monkeypatch):
    db_file = tmp_path / "test_org_member_bounds.db"
    storage = tmp_path / "files"
    monkeypatch.setenv("MJ_DB_URL", f"sqlite:///{db_file}")
    monkeypatch.setenv("MJ_STORAGE_ROOT", str(storage))
    from src import config as _cfg
    s = _cfg.settings
    monkeypatch.setattr(s, "db_url", f"sqlite:///{db_file}")
    monkeypatch.setattr(s, "storage_root", str(storage))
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


def _setup(client):
    from src.db import repo
    owner = repo.create_user("组织所有者", "employee")
    member = repo.create_user("待加成员", "employee")
    ho = {"X-API-Key": owner["api_key"]}
    r = client.post("/v1/orgs", headers=ho, json={"name": "审查组织"})
    assert r.status_code == 200, r.text
    oid = r.json()["org"]["id"]
    return owner, member, ho, oid


def test_add_member_duplicate_returns_409_not_500():
    """重复添加成员 → 409（不再 500），成员表与审计均不重复写入。"""
    from fastapi.testclient import TestClient
    from src.api.server import app
    from src.db import repo

    with TestClient(app, raise_server_exceptions=False) as client:
        owner, member, ho, oid = _setup(client)
        mid = member["user"]["id"]
        r1 = client.post(f"/v1/orgs/{oid}/members", headers=ho,
                         json={"user_id": mid, "role": "member"})
        assert r1.status_code == 200, r1.text
        audit_before = len(repo.list_audit(action="org_add_member"))

        r2 = client.post(f"/v1/orgs/{oid}/members", headers=ho,
                         json={"user_id": mid, "role": "admin"})
        assert r2.status_code == 409, r2.text
        assert "已是组织成员" in r2.json()["detail"]
        # 审计不因失败请求增加；成员角色保持 member 未被改成 admin
        assert len(repo.list_audit(action="org_add_member")) == audit_before
        det = client.get(f"/v1/orgs/{oid}", headers=ho).json()
        roles = {m["user_id"]: m["role"] for m in det["members"]}
        assert roles == {owner["user"]["id"]: "owner", mid: "member"}


def test_add_member_ghost_user_returns_404_and_not_persisted():
    """不存在的 user_id → 404，不写幽灵成员行、不写审计；组织成员数不变。"""
    from fastapi.testclient import TestClient
    from src.api.server import app
    from src.db import repo

    with TestClient(app, raise_server_exceptions=False) as client:
        owner, _member, ho, oid = _setup(client)
        audit_before = len(repo.list_audit(action="org_add_member"))
        r = client.post(f"/v1/orgs/{oid}/members", headers=ho,
                        json={"user_id": "u_ghost_does_not_exist", "role": "member"})
        assert r.status_code == 404, r.text
        assert "用户不存在" in r.json()["detail"]
        assert repo.org_member_ids(oid) == [owner["user"]["id"]]
        assert len(repo.list_audit(action="org_add_member")) == audit_before


def test_add_member_validates_user_id_bounds():
    """user_id 空白 / 超 64 字 → 400 或 422（不落库）；合法 id 裁剪首尾空白。"""
    from fastapi.testclient import TestClient
    from src.api.server import app
    from src.db import repo

    with TestClient(app, raise_server_exceptions=False) as client:
        owner, member, ho, oid = _setup(client)
        for bad in ("   ", "u" * 65):
            r = client.post(f"/v1/orgs/{oid}/members", headers=ho,
                            json={"user_id": bad, "role": "member"})
            assert r.status_code in (400, 422), r.text
        assert repo.org_member_ids(oid) == [owner["user"]["id"]]
        r = client.post(f"/v1/orgs/{oid}/members", headers=ho,
                        json={"user_id": f"  {member['user']['id']}  ", "role": "member"})
        assert r.status_code == 200, r.text
        assert r.json()["user_id"] == member["user"]["id"]
        assert set(repo.org_member_ids(oid)) == {owner["user"]["id"], member["user"]["id"]}


def test_repo_add_member_guards_directly():
    """repo 层直调同样拦截：不存在用户 NotFound、重复成员 ValueError（不再裸 IntegrityError）。"""
    from src.db import repo

    owner = repo.create_user("直调 owner", "employee")
    member = repo.create_user("直调 member", "employee")
    org = repo.create_org(owner["user"]["id"], "直调组织")
    oid = org["id"]
    with pytest.raises(repo.NotFound):
        repo.add_member(oid, "u_missing", "member")
    repo.add_member(oid, member["user"]["id"], "member")
    with pytest.raises(ValueError):
        repo.add_member(oid, member["user"]["id"], "member")
    with pytest.raises(ValueError):
        repo.add_member(oid, member["user"]["id"], "owner")
