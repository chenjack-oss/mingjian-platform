# -*- coding: utf-8 -*-
"""服务层拆分（三笔债之一：API 不再直连仓储）的架构守卫与行为单测。

背景：`src/api/server.py` 曾 2300+ 行、176 处 `repo.` 直接调用 —— 业务规则、校验、
审计全写在路由里，接第二个业务域时权限/配额/审计只能复制粘贴。已拆出
users / apps / orgs（组织·成员·租户配额·部门树）/ data 四个域 +
公共 errors/audit/common/validation/quota_service：
  - 路由只做 HTTP 关心的事（鉴权依赖 / Pydantic 出入参 / 响应透传）；
  - 服务层不 import fastapi，抛 ServiceError 子类，由 API 层异常处理器统一映射；
  - `server.py` 的 repo 调用数设**只降不升**的天花板（61），新域必须写服务层。
"""
import ast
import re
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
SERVICES = ROOT / "src" / "services"
SERVER_PY = ROOT / "src" / "api" / "server.py"
REPO_CALL_CEILING = 61       # 2026-12-17 组织域迁出后 130 → 61；只能降不能升


@pytest.fixture(autouse=True)
def _env(tmp_path, monkeypatch):
    db_file = tmp_path / "test_service_layer.db"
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
    monkeypatch.setattr(s, "redis_url", "")
    from src.db import engine as dbeng
    dbeng._engine = None
    dbeng._initialized = False
    dbeng.init_db()
    yield
    dbeng._engine = None
    dbeng._initialized = False


HDR = {"X-Admin-Token": "adm-test-token"}


def test_services_are_framework_agnostic_and_layered():
    """服务层不得 import fastapi/starlette，也不得反向 import API 层。"""
    files = sorted(SERVICES.glob("*.py"))
    assert files, "src/services 为空"
    for p in files:
        tree = ast.parse(p.read_text(encoding="utf-8"), filename=str(p))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for a in node.names:
                    assert not a.name.startswith(("fastapi", "starlette")), (p.name, a.name)
                    assert not a.name.startswith("src.api"), (p.name, a.name)
            elif isinstance(node, ast.ImportFrom):
                mod = node.module or ""
                assert not mod.startswith(("fastapi", "starlette")), (p.name, mod)
                assert not mod.startswith("src.api"), (p.name, mod)

    server_src = SERVER_PY.read_text(encoding="utf-8")
    assert "from src.services import" in server_src
    assert "ServiceError" in server_src and "@app.exception_handler(ServiceError)" in server_src


def test_api_repo_debt_ratchet_only_goes_down():
    """server.py 直连 repo 的调用数不得超过天花板（新域必须写服务层）。"""
    src = SERVER_PY.read_text(encoding="utf-8")
    calls = len(re.findall(r"\brepo\.", src))
    assert calls <= REPO_CALL_CEILING, (
        f"server.py 直连 repo 调用增加到 {calls}（天花板 {REPO_CALL_CEILING}）："
        "新业务请写进 src/services/，路由只调服务"
    )
    # 服务层确实承担了数据访问与审计
    apps_src = (SERVICES / "apps_service.py").read_text(encoding="utf-8")
    users_src = (SERVICES / "users_service.py").read_text(encoding="utf-8")
    orgs_src = (SERVICES / "orgs_service.py").read_text(encoding="utf-8")
    assert "repo.create_app(" in apps_src and "repo.rotate_app_key(" in apps_src
    assert "repo.update_user(" in users_src and "repo.count_active_admins()" in users_src
    assert "repo.create_org(" in orgs_src and "repo.update_org_quota(" in orgs_src
    assert "repo.create_department(" in orgs_src and "repo.assign_user_department(" in orgs_src
    # 路由不再内联业务实现（抽查关键规则/审计动作只存在于服务层）
    assert "不能停用或降级最后一个活跃管理员" in users_src
    assert "不能停用或降级最后一个活跃管理员" not in src
    assert "应用已停用，不能签发 Key" in apps_src and "应用已停用，不能签发 Key" not in src
    for action in ("org_create", "org_quota_update", "dept_assign_member", "dept_update"):
        assert f'"{action}"' in orgs_src and f'"{action}"' not in src, action
    assert "仅 owner/admin 可管理部门" in orgs_src and "仅 owner/admin 可管理部门" not in src


def test_users_service_validation_errors_and_last_admin_guard():
    from src.db import repo
    from src.services import users_service
    from src.services.errors import BadRequestError, ConflictError, NotFoundError, ServiceError

    created = users_service.create_user("管理员甲", "admin")
    assert created["api_key"] and created["user"]["role"] == "admin"
    assert "api_key_hash" not in created["user"] and "prev_key_hash" not in created["user"]
    uid = created["user"]["id"]
    me = repo.get_user_by_id(uid)
    assert me["role"] == "admin"

    # 校验错误 → BadRequestError（HTTP 层映射 400）
    err = pytest.raises(BadRequestError)
    with err as e1:
        users_service.update_user(uid, {"role": "superuser"})
    assert e1.value.status_code == 400 and "role 必须是" in e1.value.detail
    with pytest.raises(BadRequestError) as e2:
        users_service.update_user(uid, {})
    assert "没有可更新的字段" in e2.value.detail
    with pytest.raises(BadRequestError) as e3:
        users_service.update_user(uid, {"secret_clearance": 9})
    assert "1~3" in e3.value.detail
    with pytest.raises(BadRequestError) as e4:
        users_service.update_user(uid, {"quota_messages_per_day": -1})
    assert "0~1000000" in e4.value.detail

    # 最后一个活跃管理员保护 → ConflictError（409），且不得改库/写审计
    audit_before = len([a for a in repo.list_audit(limit=200) if a["action"] == "user_update"])
    with pytest.raises(ConflictError) as e5:
        users_service.update_user(uid, {"role": "employee"})
    assert e5.value.status_code == 409 and "最后一个活跃管理员" in e5.value.detail
    assert repo.get_user_by_id(uid)["role"] == "admin"
    assert len([a for a in repo.list_audit(limit=200) if a["action"] == "user_update"]) == audit_before

    # 正常更新：changed 记录 [旧,新]，写 user_update 审计；无变化不写库
    res = users_service.update_user(uid, {"name": "管理员乙", "quota_messages_per_day": 50})
    assert res["changed"]["name"] == ["管理员甲", "管理员乙"]
    assert res["changed"]["quota_messages_per_day"] == [None, 50]
    acts = [a for a in repo.list_audit(limit=200) if a["action"] == "user_update"]
    assert len(acts) == audit_before + 1 and "name:管理员甲->管理员乙" in acts[0]["detail"]
    same = users_service.update_user(uid, {"name": "管理员乙"})
    assert same["changed"] == {}

    # 不存在的用户 / 轮换 Key
    with pytest.raises(NotFoundError):
        users_service.update_user("u_missing", {"name": "x"})
    with pytest.raises(NotFoundError):
        users_service.rotate_user_key("u_missing")
    rot = users_service.rotate_user_key(uid)
    assert rot["api_key"] and rot["user_id"] == uid
    # 列出用户不含任何哈希
    listed = users_service.list_users()
    assert all("api_key_hash" not in u and "prev_key_hash" not in u for u in listed)
    assert issubclass(NotFoundError, ServiceError)


def test_apps_service_lifecycle_errors_and_audit():
    from src.db import repo
    from src.services import apps_service
    from src.services.errors import BadRequestError, NotFoundError

    # 管理员动作审计需要至少一个活跃 admin 作为 actor（真实环境由 X-Admin-Token 流量产生）
    repo.create_user("审计管理员", "admin")
    owner = repo.create_user("应用 owner", "employee")["user"]
    # 缺失 owner → NotFound
    with pytest.raises(NotFoundError) as e0:
        apps_service.create_app({"name": "x", "owner_id": "u_missing"})
    assert "拥有者用户不存在" in e0.value.detail
    # 非法字段 → BadRequest
    with pytest.raises(BadRequestError):
        apps_service.create_app({"name": "x", "owner_id": owner["id"],
                                 "quota_messages_per_day": -5})
    with pytest.raises(BadRequestError):
        apps_service.create_app({"name": "x", "owner_id": owner["id"],
                                 "budget_action": "explode"})

    created = apps_service.create_app({
        "name": "财务系统", "owner_id": owner["id"], "scopes": "chat,usage",
        "budget_tokens": 1000, "budget_action": "downgrade",
    })
    app_id = created["app"]["id"]
    assert created["app"]["scopes"] == "chat,usage"
    assert created["quota"]["app_id"] == app_id
    assert created["budget"]["limits"]["tokens"] == 1000
    assert created["budget"]["action"] == "downgrade"

    key = apps_service.create_app_key(app_id, "生产", None)
    assert key["api_key"].startswith("mj_app_")
    assert "key_hash" not in key["key"] and "prev_key_hash" not in key["key"]
    kid = key["key"]["id"]
    keys = apps_service.list_app_keys(app_id)
    assert keys["count"] == 1 and "key_hash" not in keys["keys"][0]

    # 轮换 / 吊销 / 不存在
    rot = apps_service.rotate_app_key(app_id, kid, grace_hours=2)
    assert rot["api_key"].startswith("mj_app_") and "key_hash" not in rot["key"]
    with pytest.raises(NotFoundError) as e1:
        apps_service.rotate_app_key(app_id, "ak_missing")
    assert "应用 Key 不存在" in e1.value.detail
    with pytest.raises(BadRequestError) as e2:
        apps_service.rotate_app_key(app_id, kid, grace_hours=99999)
    assert "0~8760" in e2.value.detail
    rev = apps_service.revoke_app_key(app_id, kid)
    assert rev["status"] == "revoked" and "key_hash" not in rev["key"]

    # 更新校验 + 停用后不能签发
    with pytest.raises(BadRequestError) as e3:
        apps_service.update_app(app_id, {"status": "paused"})
    assert "active / disabled" in e3.value.detail
    with pytest.raises(BadRequestError) as e4:
        apps_service.update_app(app_id, {"scopes": "chat,root"})
    assert "scope" in e4.value.detail.lower()
    upd = apps_service.update_app(app_id, {"status": "disabled"})
    assert upd["app"]["status"] == "disabled"
    with pytest.raises(BadRequestError) as e5:
        apps_service.create_app_key(app_id)
    assert "应用已停用" in e5.value.detail

    # 详情 / 用量 / 列表
    detail = apps_service.get_app_detail(app_id)
    assert detail["app"]["id"] == app_id and "usage" in detail and "keys" in detail
    usage = apps_service.app_usage(app_id, 7)
    assert usage["app_id"] == app_id and usage["usage"]["since_days"] == 7
    lst = apps_service.list_apps()
    assert lst["count"] >= 1 and any(a["id"] == app_id for a in lst["apps"])
    assert "chat" in lst["scope_catalog"]

    # 删除 + 再次操作 → NotFound
    assert apps_service.delete_app(app_id)["status"] == "deleted"
    with pytest.raises(NotFoundError):
        apps_service.get_app_detail(app_id)
    with pytest.raises(NotFoundError):
        apps_service.delete_app(app_id)

    # 审计动作齐全（均为管理员动作）
    acts = {a["action"] for a in repo.list_audit(limit=200)}
    assert {"app_create", "app_key_create", "app_key_rotate", "app_key_revoke",
            "app_update", "app_delete"} <= acts, acts


def test_service_error_is_mapped_to_http_and_quota_reexports():
    from fastapi.testclient import TestClient
    from src.api import quota as api_quota
    from src.api.server import app
    from src.services import quota_service
    from src.services.errors import ServiceError

    assert ServiceError in app.exception_handlers
    # api.quota 继续 re-export 服务层实现（旧导入路径零破坏）
    assert api_quota.quota_state is quota_service.quota_state
    assert api_quota.org_quota_state is quota_service.org_quota_state
    assert api_quota.app_quota_state is quota_service.app_quota_state

    with TestClient(app) as client:
        r = client.get("/v1/apps/a_missing", headers=HDR)
        assert r.status_code == 404 and r.json()["detail"] == "应用不存在"
        r2 = client.patch("/v1/users/u_missing", headers=HDR, json={"name": "x"})
        assert r2.status_code == 404 and r2.json()["detail"] == "用户不存在"
        u = client.post("/v1/users", headers=HDR, json={"name": "管理员", "role": "admin"})
        assert u.status_code == 200, u.text
        uid = u.json()["user"]["id"]
        # 最后一个活跃管理员 → 409（服务层 ConflictError 经处理器映射）
        r3 = client.patch(f"/v1/users/{uid}", headers=HDR, json={"role": "employee"})
        assert r3.status_code == 409
        assert "最后一个活跃管理员" in r3.json()["detail"]

def test_orgs_service_isolation_quota_departments_and_audit():
    """组织域迁入 orgs_service 后：越权 403 不泄漏、成员只读/管理员可写、配额与部门约束、审计齐全。"""
    from src.db import repo
    from src.services import orgs_service
    from src.services.errors import BadRequestError, ForbiddenError, NotFoundError

    # 管理员动作审计需要至少一个活跃 admin 作为 actor
    repo.create_user("审计管理员", "admin")
    owner = repo.create_user("组织 owner", "employee")["user"]
    plain = repo.create_user("普通成员", "employee")["user"]
    admin_m = repo.create_user("管理员成员", "employee")["user"]
    outsider = repo.create_user("外部用户", "employee")["user"]

    org_id = orgs_service.create_org(owner["id"], "测试组织")["org"]["id"]
    assert orgs_service.list_orgs(owner["id"])["count"] == 1

    # 越权一律 ForbiddenError（403），不返回 404、不泄漏组织是否存在
    with pytest.raises(ForbiddenError):
        orgs_service.get_org_detail(outsider["id"], org_id)
    with pytest.raises(ForbiddenError):
        orgs_service.get_org_detail(owner["id"], "org_missing")
    with pytest.raises(ForbiddenError):
        orgs_service.list_departments(outsider["id"], org_id)
    with pytest.raises(ForbiddenError):
        orgs_service.org_usage(outsider["id"], org_id)

    # 邀请成员：仅 owner/admin；角色只能是 admin/member（repo 层 ValueError → 400）
    assert orgs_service.add_member(org_id, owner["id"], plain["id"], "member")["status"] == "added"
    assert orgs_service.add_member(org_id, owner["id"], admin_m["id"], "admin")["status"] == "added"
    with pytest.raises(ForbiddenError) as e0:
        orgs_service.add_member(org_id, plain["id"], outsider["id"], "member")
    assert "仅 owner/admin" in e0.value.detail
    with pytest.raises(BadRequestError):
        orgs_service.add_member(org_id, owner["id"], outsider["id"], "owner")
    detail = orgs_service.get_org_detail(plain["id"], org_id)
    assert detail["org"]["id"] == org_id
    assert {m["user_id"] for m in detail["members"]} == {owner["id"], plain["id"], admin_m["id"]}

    # owner 保护：不可改 owner 角色、不可移除 owner、仅 owner 可删组织
    with pytest.raises(ForbiddenError):
        orgs_service.update_member(org_id, owner["id"], owner["id"], "member")
    with pytest.raises(ForbiddenError):
        orgs_service.remove_member(org_id, owner["id"], owner["id"])
    with pytest.raises(ForbiddenError):
        orgs_service.delete_org(plain["id"], org_id)
    # admin 可改/移除普通成员；不存在 → NotFound
    assert orgs_service.update_member(org_id, plain["id"], admin_m["id"], "admin")["role"] == "admin"
    assert orgs_service.update_member(org_id, plain["id"], owner["id"], "member")["role"] == "member"
    with pytest.raises(NotFoundError):
        orgs_service.remove_member(org_id, "u_missing", owner["id"])

    # 租户配额：普通成员只读（无成员消耗明细），仅 owner/admin 可改；显式 null=继承默认
    q_plain = orgs_service.org_quota_get(plain["id"], org_id)
    assert q_plain["can_edit"] is False and "members_today" not in q_plain
    assert q_plain["my_role"] == "member"
    with pytest.raises(ForbiddenError) as e1:
        orgs_service.org_quota_update(plain["id"], org_id, {"quota_messages_per_day": 100})
    assert "仅组织 owner/admin 可修改租户配额" in e1.value.detail
    q_owner = orgs_service.org_quota_get(owner["id"], org_id)
    assert q_owner["can_edit"] is True and "members_today" in q_owner
    upd = orgs_service.org_quota_update(owner["id"], org_id, {
        "quota_messages_per_day": 500, "quota_searches_per_day": None})
    assert upd["changed"]["quota_messages_per_day"] == [None, 500]
    assert repo.get_org_row(org_id)["quota_messages_per_day"] == 500
    with pytest.raises(BadRequestError) as e2:
        orgs_service.org_quota_update(owner["id"], org_id, {})
    assert "没有可更新的字段" in e2.value.detail
    with pytest.raises(BadRequestError):
        orgs_service.org_quota_update(owner["id"], org_id, {"quota_messages_per_day": -1})
    with pytest.raises(ForbiddenError):
        orgs_service.org_quota_update(owner["id"], "org_missing",
                                      {"quota_messages_per_day": 1})

    # 组织用量 / 预算视图：成员可查用量，预算仅 owner/admin
    usage = orgs_service.org_usage(plain["id"], org_id)
    assert usage["org_id"] == org_id and usage["member_count"] == 3
    with pytest.raises(ForbiddenError) as e3:
        orgs_service.org_budgets_view(plain["id"], org_id)
    assert "仅 owner/admin 可查看组织预算" in e3.value.detail
    assert isinstance(orgs_service.org_budgets_view(owner["id"], org_id), dict)

    # 部门树：成员可读不可写；预算字段校验；分配/移除成员；删除约束
    with pytest.raises(ForbiddenError) as e4:
        orgs_service.create_department(plain["id"], org_id, "越权部门")
    assert "仅 owner/admin 可管理部门" in e4.value.detail
    root = orgs_service.create_department(owner["id"], org_id, "技术部")["department"]
    child = orgs_service.create_department(owner["id"], org_id, "算法组", root["id"])["department"]
    assert root["path"] == f"/{root['id']}/" and child["path"] == f"/{root['id']}/{child['id']}/"
    assert orgs_service.list_departments(plain["id"], org_id)["count"] == 2
    with pytest.raises(NotFoundError):
        orgs_service.create_department(owner["id"], org_id, "x", "d_missing")
    with pytest.raises(BadRequestError):
        orgs_service.update_department(owner["id"], org_id, child["id"], {})
    with pytest.raises(BadRequestError):
        orgs_service.update_department(owner["id"], org_id, child["id"], {"budget_action": "explode"})
    mv = orgs_service.update_department(owner["id"], org_id, child["id"],
                                        {"name": "算法与模型组", "budget_tokens": 1000,
                                         "budget_action": "downgrade"})
    assert mv["department"]["name"] == "算法与模型组"
    assert mv["department"]["budget_tokens"] == 1000
    with pytest.raises(NotFoundError):
        orgs_service.update_department(owner["id"], org_id, "d_missing", {"name": "x"})

    assigned = orgs_service.assign_department_member(owner["id"], org_id, child["id"], plain["id"])
    assert assigned["status"] == "assigned" and assigned["user"]["dept_id"] == child["id"]
    assert "api_key_hash" not in assigned["user"]
    with pytest.raises(ForbiddenError):
        orgs_service.assign_department_member(owner["id"], org_id, child["id"], outsider["id"])
    with pytest.raises(BadRequestError) as e5:
        orgs_service.delete_department(owner["id"], org_id, root["id"])
    assert "子部门" in e5.value.detail
    with pytest.raises(BadRequestError) as e6:
        orgs_service.delete_department(owner["id"], org_id, child["id"])
    assert "用户" in e6.value.detail
    rm = orgs_service.remove_department_member(owner["id"], org_id, child["id"], plain["id"])
    assert rm["status"] == "removed" and rm["user"]["dept_id"] is None
    assert orgs_service.delete_department(owner["id"], org_id, child["id"])["status"] == "deleted"
    assert orgs_service.delete_department(owner["id"], org_id, root["id"])["status"] == "deleted"
    with pytest.raises(NotFoundError):
        orgs_service.delete_department(owner["id"], org_id, root["id"])

    # 删除组织（仅 owner）+ 审计动作齐全
    assert orgs_service.delete_org(owner["id"], org_id)["status"] == "deleted"
    acts = {a["action"] for a in repo.list_audit(limit=300)}
    assert {"org_create", "org_add_member", "org_update_member", "org_quota_update",
            "dept_create", "dept_update", "dept_assign_member", "dept_remove_member",
            "dept_delete", "org_delete"} <= acts, acts
