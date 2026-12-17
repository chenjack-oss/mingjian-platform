# -*- coding: utf-8 -*-
"""服务层拆分（三笔债之一：API 不再直连仓储）的架构守卫与行为单测。

背景：`src/api/server.py` 曾 2300+ 行、176 处 `repo.` 直接调用 —— 业务规则、校验、
审计全写在路由里，接第二个业务域时权限/配额/审计只能复制粘贴。已拆出
users / apps / orgs（组织·成员·租户配额·部门树）/ sessions（会话·消息重放·反馈）/
files（上传文件）/ usage（用量成本）/ memories / audit / tasks / data 等全部域 +
公共 errors/audit/common/validation/quota_service：
  - 路由只做 HTTP 关心的事（鉴权依赖 / Pydantic 出入参 / 响应透传）；
  - 服务层不 import fastapi，抛 ServiceError 子类，由 API 层异常处理器统一映射；
  - `server.py` 的 repo 调用数设**只降不升**的天花板（0），API 层不再 import repo。
"""
import ast
import re
from pathlib import Path

import pytest

from src.identity.namespace import make_thread_id

ROOT = Path(__file__).resolve().parents[1]
SERVICES = ROOT / "src" / "services"
SERVER_PY = ROOT / "src" / "api" / "server.py"
REPO_CALL_CEILING = 0        # 2026-12-17 全部域迁出后 25 → 0；只能降不能升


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
    sess_src = (SERVICES / "sessions_service.py").read_text(encoding="utf-8")
    assert "repo.get_session(" in sess_src and "repo.delete_messages_after(" in sess_src
    assert "repo.add_feedback(" in sess_src and "repo.list_feedback(" in sess_src
    # 会话/消息/反馈的关键规则只在服务层（路由不再内联）
    for phrase in ("无权访问该会话", "只能对用户消息重新生成或编辑重问",
                   "原消息内容为空，无法重新生成", "无权评价该消息"):
        assert phrase in sess_src and phrase not in src, phrase
    # 第四刀：文件 / 用量 / 记忆 / 审计 / 任务五域也全部进服务层，API 不再 import repo
    assert "import repo" not in src
    files_src = (SERVICES / "files_service.py").read_text(encoding="utf-8")
    usage_src = (SERVICES / "usage_service.py").read_text(encoding="utf-8")
    mem_src = (SERVICES / "memories_service.py").read_text(encoding="utf-8")
    audit_src = (SERVICES / "audit_service.py").read_text(encoding="utf-8")
    tasks_src = (SERVICES / "tasks_service.py").read_text(encoding="utf-8")
    assert "repo.add_file(" in files_src and "repo.add_usage(" in files_src
    assert "repo.token_usage(" in usage_src and "repo.usage_summary(" in usage_src
    assert "repo.delete_memory(" in mem_src and "repo.list_memories(" in mem_src
    assert "repo.list_audit(" in audit_src
    assert "repo.add_audit(" in tasks_src and "tasks.cancel(" in tasks_src
    assert "gate_result" in tasks_src and "content_gate.gate_output(" in tasks_src
    for phrase in ("文件记录存在但磁盘上已丢失", "文件不存在"):
        assert phrase in files_src and phrase not in src, phrase
    for phrase in ("仅管理员可查看全部审计日志", "记忆不存在或无权删除"):
        assert phrase not in src, phrase
    for phrase in ("任务不存在", "不支持重跑", "不支持续跑", "任务无法取消"):
        assert phrase in tasks_src and phrase not in src, phrase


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

def test_sessions_service_lifecycle_replay_and_feedback():
    """会话/消息/反馈域迁入 sessions_service 后：归属 403/404、重放顺序、rating 校验与裁剪。"""
    from src.db import repo
    from src.services import sessions_service
    from src.services.errors import BadRequestError, ForbiddenError, NotFoundError

    owner = repo.create_user("会话 owner", "employee")["user"]
    other = repo.create_user("其他人", "employee")["user"]
    owner_id, other_id = owner["id"], other["id"]

    # 创建：preferred_tier 校验（400）
    with pytest.raises(BadRequestError) as e0:
        sessions_service.create_session(owner_id, "x", "turbo")
    assert "preferred_tier 必须是 auto 或" in e0.value.detail
    created = sessions_service.create_session(owner_id, "原会话", "auto")
    sid = created["session"]["id"]
    assert created["thread_id"] == make_thread_id(owner_id, sid)
    assert created["session"]["title"] == "原会话"

    # 列表按用户隔离
    assert [x["id"] for x in sessions_service.list_sessions(owner_id)["sessions"]] == [sid]
    assert sessions_service.list_sessions(other_id)["sessions"] == []

    # 详情 / 更新：越权 403、不存在 404（不泄漏）
    detail = sessions_service.get_session_detail(owner_id, sid)
    assert detail["session"]["id"] == sid and detail["messages"] == []
    assert detail["thread_id"] == make_thread_id(owner_id, sid)
    with pytest.raises(ForbiddenError) as e1:
        sessions_service.get_session_detail(other_id, sid)
    assert e1.value.detail == "无权访问该会话"
    with pytest.raises(NotFoundError) as e2:
        sessions_service.get_session_detail(owner_id, "s_missing")
    assert e2.value.detail == "会话不存在"
    upd = sessions_service.update_session(owner_id, sid, {"title": "新标题", "status": None})
    assert upd["session"]["title"] == "新标题"
    with pytest.raises(ForbiddenError):
        sessions_service.update_session(other_id, sid, {"title": "越权"})
    with pytest.raises(NotFoundError):
        sessions_service.update_session(owner_id, "s_missing", {"title": "x"})

    # 消息重放：角色 / 会话归属 / 内容校验（都在做破坏性变更之前）
    m_user = repo.add_message(sid, owner_id, "user", "原始问题", tier="direct")
    m_asst = repo.add_message(sid, owner_id, "assistant", "原始回答", tier="direct")
    m_user2 = repo.add_message(sid, owner_id, "user", "第二轮问题", tier="direct")
    with pytest.raises(ForbiddenError) as e3:
        sessions_service.get_user_message(other_id, m_user)
    assert e3.value.detail == "无权操作该消息"
    with pytest.raises(NotFoundError):
        sessions_service.get_user_message(owner_id, 999999)
    with pytest.raises(NotFoundError):
        sessions_service.resolve_replay(owner_id, "s_other", m_user, True, "x")
    with pytest.raises(ForbiddenError):
        sessions_service.resolve_replay(other_id, sid, m_user, True, "x")
    with pytest.raises(BadRequestError) as e4:
        sessions_service.resolve_replay(owner_id, sid, m_asst, False, None)
    assert e4.value.detail == "只能对用户消息重新生成或编辑重问"
    with pytest.raises(BadRequestError) as e5:
        sessions_service.resolve_replay(owner_id, sid, m_user, True, "   ")
    assert e5.value.detail == "编辑重问需要提供新的 content"
    q, edit = sessions_service.resolve_replay(owner_id, sid, m_user, False, None)
    assert q == "原始问题" and edit is None
    q2, edit2 = sessions_service.resolve_replay(owner_id, sid, m_user, True, " 修改后的问题 ")
    assert q2 == "修改后的问题" and edit2 == "修改后的问题"

    # 编辑重问落库：改正文 + 截断其后消息（含后续轮次）；再对同 id 重放 → 仅剩该 user 消息
    sessions_service.apply_replay(owner_id, sid, m_user, edit2)
    msgs = repo.list_messages(owner_id, sid)
    assert len(msgs) == 1 and msgs[0]["id"] == m_user and msgs[0]["content"] == "修改后的问题"
    with pytest.raises(NotFoundError):
        sessions_service.apply_replay(owner_id, sid, m_user2, None)
    with pytest.raises(NotFoundError):
        sessions_service.apply_replay(other_id, sid, m_user, "越权")

    # 反馈：rating 校验 / 归属 / 存在性 / 裁剪 / 列表过滤（D8-9 补口后 add_feedback 为 async）
    import asyncio
    af = lambda *a, **k: asyncio.run(sessions_service.add_feedback(*a, **k))
    with pytest.raises(BadRequestError) as e6:
        af(owner_id, m_user, 0)
    assert e6.value.detail == "rating 必须是 1 或 -1"
    with pytest.raises(ForbiddenError) as e7:
        af(other_id, m_user, 1, "越权")
    assert e7.value.detail == "无权评价该消息"
    with pytest.raises(NotFoundError):
        af(owner_id, 999999, 1)
    fb = af(owner_id, m_user, 1, "  很有用  ", " accurate ")
    assert fb["feedback"]["rating"] == 1
    assert fb["feedback"]["comment"] == "很有用" and fb["feedback"]["reason_tag"] == "accurate"
    upd_fb = af(owner_id, m_user, -1, "改主意了", "wrong")
    assert upd_fb["feedback"]["id"] == fb["feedback"]["id"]
    with pytest.raises(BadRequestError) as e8:
        sessions_service.list_feedback(limit=10, rating=2)
    assert e8.value.detail == "rating 只能是 1 / -1"
    assert sessions_service.list_feedback(limit=10, rating=1)["count"] == 0
    lst = sessions_service.list_feedback(limit=9999, rating=-1)
    assert lst["count"] == 1 and lst["feedback"][0]["comment"] == "改主意了"


def test_files_usage_memories_audit_services(tmp_path, monkeypatch):
    """第四刀四域：文件上传/下载定位、用量成本、记忆列表删除、审计权限与过滤。"""
    from src.config import settings
    from src.db import repo
    from src.services import (audit_service, files_service, memories_service,
                              usage_service)
    from src.services.errors import (ForbiddenError, GoneError, NotFoundError,
                                     PayloadTooLargeError)

    owner = repo.create_user("资源 owner", "employee")["user"]
    other = repo.create_user("资源 other", "employee")["user"]
    admin = repo.create_user("资源 admin", "admin")["user"]
    owner_id, other_id, admin_id = owner["id"], other["id"], admin["id"]
    sid = repo.create_session(owner_id, "文件会话")["id"]

    # ---- 文件 ----
    with pytest.raises(NotFoundError) as e0:
        files_service.upload_file(owner_id, "s_missing", "a.pdf", b"x")
    assert e0.value.detail == "会话不存在"
    # Windows 反斜杠路径只保留 basename（防路径穿越）；落盘 + files 表 + upload 用量
    out = files_service.upload_file(owner_id, sid, "C:\\dir\\报告.pdf", b"hello")
    rec = out["file"]
    assert rec["filename"] == "报告.pdf" and rec["size"] == 5 and rec["session_id"] == sid
    assert Path(rec["storage_path"]).read_bytes() == b"hello"
    assert repo.usage_summary(owner_id).get("upload") == 1
    with pytest.raises(ForbiddenError):
        files_service.upload_file(other_id, sid, "x.txt", b"x")
    monkeypatch.setattr(settings, "max_upload_mb", 0)
    with pytest.raises(PayloadTooLargeError) as e1:
        files_service.upload_file(owner_id, sid, "big.bin", b"1")
    assert e1.value.status_code == 413 and "文件超过 0MB 上限" in e1.value.detail
    monkeypatch.undo()

    assert [f["id"] for f in files_service.list_files(owner_id)["files"]] == [rec["id"]]
    assert files_service.list_files(other_id)["files"] == []
    assert files_service.list_files(owner_id, "s_other")["files"] == []
    got = files_service.get_file_for_download(owner_id, rec["id"])
    assert got["id"] == rec["id"]
    # 不存在与越权统一 404「文件不存在」（不泄露存在性）
    with pytest.raises(NotFoundError) as e2:
        files_service.get_file_for_download(other_id, rec["id"])
    assert e2.value.detail == "文件不存在"
    with pytest.raises(NotFoundError) as e3:
        files_service.get_file_for_download(owner_id, "f_missing")
    assert e3.value.detail == "文件不存在"
    Path(rec["storage_path"]).unlink()
    with pytest.raises(GoneError) as e4:
        files_service.get_file_for_download(owner_id, rec["id"])
    assert e4.value.status_code == 410 and "磁盘上已丢失" in e4.value.detail

    # ---- 用量与成本 ----
    repo.add_usage(owner_id, "token_input", 1000, model="m-test")
    repo.add_usage(owner_id, "token_output", 500, model="m-test")
    assert usage_service.summary(owner_id)["token_input"] == 1000
    monkeypatch.setattr(settings, "llm_price_input_per_million", 2.0)
    monkeypatch.setattr(settings, "llm_price_output_per_million", 4.0)
    cv = usage_service.cost_view(owner_id, since_days=30)
    assert cv["totals"] == {"input_tokens": 1000, "output_tokens": 500, "cost": 0.004}
    assert cv["by_model"][0]["model"] == "m-test" and cv["by_model"][0]["cost"] == 0.004
    assert cv["prices"]["currency"] == "CNY"
    monkeypatch.setattr(settings, "llm_price_input_per_million", 0.0)
    monkeypatch.setattr(settings, "llm_price_output_per_million", 0.0)
    cv0 = usage_service.cost_view(owner_id, since_days=9999)
    assert cv0["since_days"] == 365 and cv0["totals"]["cost"] is None
    assert "cost" not in cv0["by_model"][0]
    # usage_view：个人层 + 租户/应用占位（tenant 为空字典）
    uv = usage_service.usage_view({**owner, "role": "employee"}, {})
    assert uv["user_id"] == owner_id and "user" in uv["quota"] and "app" in uv["quota"]
    assert uv["quota"]["messages_per_day"] is not None

    # ---- 长期记忆 ----
    repo.upsert_memory(owner_id, "user", "fact", "喜欢简洁回答")
    repo.upsert_memory(other_id, "user", "fact", "别人的记忆")
    lst = memories_service.list_memories(owner_id, scope="user", limit=9999)
    assert lst["count"] == 1 and lst["memories"][0]["content"] == "喜欢简洁回答"
    assert memories_service.list_memories(owner_id, scope="org")["count"] == 0
    mid = lst["memories"][0]["id"]
    with pytest.raises(NotFoundError) as e5:
        memories_service.delete_memory(other_id, mid)
    assert e5.value.detail == "记忆不存在或无权删除"
    with pytest.raises(NotFoundError):
        memories_service.delete_memory(owner_id, "mem_missing")
    deleted = memories_service.delete_memory(owner_id, mid)
    assert deleted == {"status": "deleted", "memory_id": mid}
    acts = [a["action"] for a in repo.list_audit(user_id=owner_id, limit=100)]
    assert "memory_delete" in acts

    # ---- 审计查询 ----
    repo.add_audit(owner_id, "content_blocked", target="gate",
                   detail='{"direction":"input","hits":1}')
    repo.add_audit(other_id, "org_create", target="o_x", detail="name=x")
    mine = audit_service.list_audit(owner, limit=50)
    assert mine["scope"] == "self" and all(a["user_id"] == owner_id for a in mine["audit"])
    with pytest.raises(ForbiddenError) as e6:
        audit_service.list_audit(owner, limit=50, all_users=1)
    assert e6.value.detail == "仅管理员可查看全部审计日志"
    full = audit_service.list_audit(admin, limit=100, all_users=1)
    assert full["scope"] == "all" and {a["user_id"] for a in full["audit"]} >= {owner_id, other_id}
    filt = audit_service.list_audit(admin, limit=50, action="org_create", all_users=1)
    assert filt["audit"] and all(a["action"] == "org_create" for a in filt["audit"])
    blocked = audit_service.content_blocked(limit=9999)
    assert any(i["action"] == "content_blocked" for i in blocked["items"])
    assert audit_service.content_blocked(limit=0)["count"] >= 0


def test_tasks_service_error_mapping_audit_and_conflicts(monkeypatch):
    """第四刀任务域：不存在/越权 → 404 任务不存在；状态冲突 → 409；取消/续跑写审计。"""
    import asyncio
    from src.db import repo
    from src.services import tasks_service
    from src.services.errors import ConflictError, NotFoundError

    owner = repo.create_user("任务 owner", "employee")["user"]
    other = repo.create_user("任务 other", "employee")["user"]
    sid = repo.create_session(owner["id"], "任务会话")["id"]

    with pytest.raises(NotFoundError) as e0:
        asyncio.run(tasks_service.get_task(owner["id"], "t_missing"))
    assert e0.value.detail == "任务不存在"
    with pytest.raises(NotFoundError) as e1:
        asyncio.run(tasks_service.get_task(other["id"], "t_missing"))
    assert e1.value.detail == "任务不存在"

    done = repo.create_task(owner["id"], sid, "direct", "q-done")
    repo.update_task(done["id"], status="success", result="ok")
    got = asyncio.run(tasks_service.get_task(owner["id"], done["id"]))
    assert got["id"] == done["id"] and got["status"] == "success"
    with pytest.raises(NotFoundError) as e2:
        asyncio.run(tasks_service.get_task(other["id"], done["id"]))
    assert e2.value.detail == "任务不存在"

    # 状态冲突统一 409（ConflictError），措辞保持原样
    with pytest.raises(ConflictError) as e3:
        asyncio.run(tasks_service.retry_task(owner["id"], done["id"]))
    assert e3.value.status_code == 409 and "不支持重跑（仅 stalled/failure 可重跑）" in e3.value.detail
    with pytest.raises(ConflictError) as e4:
        tasks_service.cancel_task(owner["id"], done["id"])
    assert "任务无法取消（already_finished）" in e4.value.detail
    with pytest.raises(NotFoundError):
        tasks_service.cancel_task(other["id"], done["id"])

    # 取消成功写 task_cancel 审计（打桩 dispatch.cancel 避免依赖 broker）
    pend = repo.create_task(owner["id"], sid, "direct", "q-pend")
    monkeypatch.setattr(tasks_service.tasks, "cancel",
                        lambda uid, tid: {"ok": True, "reason": "revoked", "status": "revoked"})
    res = tasks_service.cancel_task(owner["id"], pend["id"])
    assert res == {"status": "revoked", "task_id": pend["id"]}
    acts = [(a["action"], a["target"]) for a in repo.list_audit(user_id=owner["id"], limit=50)]
    assert ("task_cancel", pend["id"]) in acts

    # 续跑状态冲突 / 成功写审计（打桩 dispatch.resume）
    row = repo.get_task_for(owner["id"], pend["id"])
    with pytest.raises(ConflictError) as e5:
        asyncio.run(tasks_service.resume_task(owner["id"], pend["id"], True, ["a"]))
    assert "不支持续跑（仅 interrupted 可续跑）" in e5.value.detail

    async def _fake_resume(uid, tid, confirmation):
        row2 = dict(repo.get_task_for(uid, tid))
        row2["status"] = "interrupted"
        return True, row2
    monkeypatch.setattr(tasks_service.tasks, "resume", _fake_resume)
    row2 = asyncio.run(tasks_service.resume_task(owner["id"], pend["id"], True, ["步骤1", "步骤2"]))
    assert row2["status"] == "interrupted"
    audits = repo.list_audit(user_id=owner["id"], limit=50)
    tr = [a for a in audits if a["action"] == "task_resume"]
    assert tr and tr[0]["detail"] == "confirmed=True, plan_count=2"
    with pytest.raises(NotFoundError):
        asyncio.run(tasks_service.resume_task(other["id"], pend["id"], True, None))
