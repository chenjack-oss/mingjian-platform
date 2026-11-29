# -*- coding: utf-8 -*-
"""P3 三角色端到端权限测试 + 审计日志验证。

用「真实工具 invoke」跑，验证：
  1. 员工越权调 HR 工具 → 被拦 + 审计记 deny；
  2. 经理调知识库 → 放行 + 审计记 allow；
  3. 三角色对同一份 HR 机密文档的可见性差异；
  4. 审计记录字段完整（谁/角色/动作/资源/决策/依据）。
"""
import pytest


@pytest.fixture(autouse=True)
def _env(tmp_path, monkeypatch):
    db_file = tmp_path / "test_p3.db"
    monkeypatch.setenv("MJ_DB_URL", f"sqlite:///{db_file}")
    from src import config as _cfg
    monkeypatch.setattr(_cfg.settings, "db_url", f"sqlite:///{db_file}")
    from src.db import engine as dbeng
    dbeng._engine = None
    dbeng._initialized = False
    dbeng.init_db()
    yield
    dbeng._engine = None
    dbeng._initialized = False


def _u(uid, role, dept="d_ai"):
    return {"id": uid, "role": role, "dept_id": dept, "secret_clearance": None}


def test_员工越权调HR工具被拦且审计记deny(monkeypatch):
    from langchain_core.tools import tool

    from src.authz import audit, gateway as gw

    @tool
    def hr_query(target_id: str = "") -> str:
        """人事查询（仅 HR）"""
        return "secret"

    monkeypatch.setattr(gw, "_current_user", lambda: _u("e1", "employee"))
    guarded = gw.wrap_tools_with_authz([hr_query])
    out = guarded[0].invoke({"target_id": "e1"})
    assert out.get("denied") is True

    logs = [l for l in audit.list_for() if l["resource_id"] == "hr_query"]
    assert logs and logs[0]["decision"] == "deny"


def test_经理调知识库放行且审计记allow(monkeypatch):
    from langchain_core.tools import tool

    from src.authz import audit, gateway as gw

    @tool
    def kb_search(query: str = "") -> str:
        """知识库检索"""
        return "hit"

    monkeypatch.setattr(gw, "_current_user", lambda: _u("m1", "manager"))
    guarded = gw.wrap_tools_with_authz([kb_search])
    assert guarded[0].invoke({"query": "x"}) == "hit"

    logs = [l for l in audit.list_for() if l["resource_id"] == "kb_search"]
    assert logs and logs[0]["decision"] == "allow"


def test_三角色对同一HR机密文档的可见性差异():
    from src.authz import can_view_with_rebac

    doc = {"owner_id": "h1", "dept_id": "d_hr", "secret_level": 3}

    assert not can_view_with_rebac(_u("e1", "employee", "d_ai"), doc)   # 员工跨部门 → 拒
    assert not can_view_with_rebac(_u("m1", "manager", "d_ai"), doc)    # 经理跨部门且非上级 → 拒
    assert can_view_with_rebac(_u("h1", "hr", "d_hr"), doc)             # HR 同部门 → 放行


def test_审计记录字段完整():
    from src.authz import audit

    audit.record(_u("h1", "hr", "d_hr"), "view_doc", "document",
                 "doc_hr", False, "跨部门拒绝")
    logs = [l for l in audit.list_for() if l["resource_id"] == "doc_hr"]
    assert logs
    row = logs[0]
    assert row["user_id"] == "h1"
    assert row["role"] == "hr"
    assert row["action"] == "view_doc"
    assert row["resource_type"] == "document"
    assert row["decision"] == "deny"
    assert "跨部门" in row["reason"]


def test_审计失败不抛异常():
    from src.authz import audit
    # 传 None 用户也不应抛（审计是旁路）
    audit.record(None, "tool_call", "tool", "x", False, "no user")
