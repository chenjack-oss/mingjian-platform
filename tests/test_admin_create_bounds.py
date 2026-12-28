# -*- coding: utf-8 -*-
"""管理写接口创建边界回归（2026-12-28 审查，第五十四轮）。

审查发现（源码 + 实测复现）：
  1. `POST /v1/users` 的 `name` 无长度/空白校验：`users.name` 是 `String(128)`，SQLite 不拦，
     Postgres 超长会 DataError → 500；`role` 无枚举校验，`role="root"` 也能 200 落库
     （而 `PATCH /v1/users/{id}` 只认 employee/manager/hr/admin 四档）；
  2. 默认角色 `"user"` 不在四档里：Tool Gateway 按 employee 放行工具，但 `authorizer.clearance_of`
     落到兜底 1（公开）→ 同一批旧默认用户「工具权限=employee、密级=1」两处口径不一致；
  3. `POST /v1/orgs` 的空白组织名（"   "）能 200 落库（原样保存空格）；
  4. `POST /v1/apps` 的空白名称在 repo 层静默回落成 app_id，而不是像 `PATCH` 那样 400。
"""
import pytest


@pytest.fixture(autouse=True)
def _env(tmp_path, monkeypatch):
    db_file = tmp_path / "test_admin_create_bounds.db"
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


def _user(client, name="普通员工", role="employee"):
    r = client.post("/v1/users", headers=HDR, json={"name": name, "role": role})
    assert r.status_code == 200, r.text
    d = r.json()
    return d["user"]["id"], {"X-API-Key": d["api_key"]}


def test_create_user_validates_name_and_role_and_normalizes_legacy():
    """创建用户：name 空白/超长 400 不落库；非法 role 400；省略 role 默认 employee；旧 user 归一。"""
    from fastapi.testclient import TestClient
    from src.api.server import app
    from src.db import repo
    from src.services.users_service import USER_NAME_MAX_LEN

    with TestClient(app) as client:
        before = len(repo.list_users())

        # 空白 / 超长 name → 400，不落库、不写审计
        for bad_name in ("", "   ", "长" * (USER_NAME_MAX_LEN + 1)):
            r = client.post("/v1/users", headers=HDR,
                            json={"name": bad_name, "role": "employee"})
            assert r.status_code == 400, r.text
            assert "name" in r.json()["detail"]
        # 非法 role → 400，不落库、不写审计
        r = client.post("/v1/users", headers=HDR, json={"name": "坏角色", "role": "root"})
        assert r.status_code == 400, r.text
        assert "role" in r.json()["detail"]
        assert len(repo.list_users()) == before
        assert repo.list_audit(action="user_create") == []

        # 省略 role → 默认 employee；name 裁剪首尾空白；审计 detail 用裁剪后的值
        r = client.post("/v1/users", headers=HDR, json={"name": "  默认角色  "})
        assert r.status_code == 200, r.text
        d = r.json()
        assert d["user"]["role"] == "employee"
        assert d["user"]["name"] == "默认角色"
        rows = repo.list_audit(user_id=d["user"]["id"], action="user_create")
        assert len(rows) == 1 and "name=默认角色, role=employee" in rows[0]["detail"]

        # 显式旧角色 "user" 兼容归一为 employee
        r = client.post("/v1/users", headers=HDR, json={"name": "旧客户端", "role": "user"})
        assert r.status_code == 200, r.text
        assert r.json()["user"]["role"] == "employee"

        # 恰好 128 字可创建
        r = client.post("/v1/users", headers=HDR,
                        json={"name": "名" * USER_NAME_MAX_LEN, "role": "hr"})
        assert r.status_code == 200, r.text
        assert r.json()["user"]["role"] == "hr"


def test_legacy_user_role_clearance_matches_employee():
    """旧默认角色 user 的密级上限与 employee 一致（2），不再掉到兜底 1=公开。"""
    from src.authz.authorizer import clearance_of

    assert clearance_of({"role": "user"}) == clearance_of({"role": "employee"}) == 2
    # 显式 secret_clearance 仍优先
    assert clearance_of({"role": "user", "secret_clearance": 3}) == 3
    # 未知角色 / 空用户仍 fail-closed 到 1
    assert clearance_of({"role": "root"}) == 1
    assert clearance_of({}) == 1
    assert clearance_of({"id": "u1"}) == 2     # 有用户但无 role → 默认 employee


def test_create_org_validates_and_trims_name():
    """创建组织：空白名 400 不落库；超长 400/422；合法名裁剪空白并写审计。"""
    from fastapi.testclient import TestClient
    from src.api.server import app
    from src.db import repo

    with TestClient(app) as client:
        _uid, key = _user(client)
        r = client.post("/v1/orgs", headers=key, json={"name": "   "})
        assert r.status_code == 400, r.text
        assert "组织名称" in r.json()["detail"]
        r = client.post("/v1/orgs", headers=key, json={"name": "组" * 129})
        assert r.status_code in (400, 422), r.text
        assert len(repo.list_orgs(_uid)) == 0

        r = client.post("/v1/orgs", headers=key, json={"name": "  研发一组  "})
        assert r.status_code == 200, r.text
        org = r.json()["org"]
        assert org["name"] == "研发一组"
        rows = repo.list_audit(user_id=_uid, action="org_create")
        assert len(rows) == 1 and rows[0]["detail"] == "name=研发一组"


def test_create_app_validates_and_trims_name():
    """创建应用：空白名 400（不再静默回落 app_id）、超长 400/422、合法名裁剪空白并写审计。"""
    from fastapi.testclient import TestClient
    from src.api.server import app
    from src.db import repo

    repo.create_user("创建边界管理员", "admin")      # admin_audit 需要活跃管理员作为 actor
    with TestClient(app) as client:
        owner_id, _key = _user(client)
        before = len(client.get("/v1/apps", headers=HDR).json()["apps"])

        r = client.post("/v1/apps", headers=HDR, json={"name": "   ", "owner_id": owner_id})
        assert r.status_code == 400, r.text
        assert "name" in r.json()["detail"]
        r = client.post("/v1/apps", headers=HDR,
                        json={"name": "应" * 129, "owner_id": owner_id})
        assert r.status_code in (400, 422), r.text
        after = len(client.get("/v1/apps", headers=HDR).json()["apps"])
        assert after == before

        r = client.post("/v1/apps", headers=HDR,
                        json={"name": "  财务助手  ", "owner_id": owner_id})
        assert r.status_code == 200, r.text
        app_row = r.json()["app"]
        assert app_row["name"] == "财务助手" and app_row["id"] != app_row["name"]
        rows = repo.list_audit(action="app_create")
        assert len(rows) == 1 and "name=财务助手" in rows[0]["detail"]

        # PATCH 空白名仍 400，与创建同口径
        r = client.patch(f"/v1/apps/{app_row['id']}", headers=HDR, json={"name": "  "})
        assert r.status_code == 400, r.text
