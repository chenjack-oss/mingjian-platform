# -*- coding: utf-8 -*-
"""权限白名单回归测试（2026-12-16 发现的两个集成 bug 的锁定用例）。

背景：
1. 旧库/新建用户的默认 role 是 "user"，不在 TOOL_ROLE_ALLOW 四档里 → 任何工具都被拒；
2. employee 白名单只列了基础工具，漏了业务 MCP 工具（query_order 等）→ 业务查询全被拒。
"""
from src.authz.gateway import TOOL_ROLE_ALLOW, check_tool_permission


def _u(role, uid="u1"):
    return {"id": uid, "role": role, "dept_id": "d_sales", "secret_clearance": 2}


def test_default_role_user_alias_as_employee():
    ok, reason = check_tool_permission("query_order", {"order_id": "SO-900188"}, _u("user"))
    assert ok, f"默认 role=user 应按 employee 处理: {reason}"


def test_employee_can_use_business_tools():
    for tool in ("query_order", "query_stock", "query_customer", "low_stock", "create_ticket"):
        ok, reason = check_tool_permission(tool, {}, _u("employee"))
        assert ok, f"employee 应可用 {tool}: {reason}"


def test_employee_cannot_use_privileged_tools():
    for tool in ("hr_query", "team_report", "query_employee"):
        ok, _ = check_tool_permission(tool, {}, _u("employee"))
        assert not ok, f"employee 不应可用 {tool}"


def test_manager_has_team_report_not_hr_query():
    assert check_tool_permission("team_report", {}, _u("manager"))[0]
    assert not check_tool_permission("hr_query", {}, _u("manager"))[0]


def test_hr_has_hr_query_and_employee_info_not_team_report():
    assert check_tool_permission("hr_query", {}, _u("hr"))[0]
    assert check_tool_permission("query_employee", {"employee_id": "e1"}, _u("hr"))[0]
    assert not check_tool_permission("team_report", {}, _u("hr"))[0]


def test_admin_allows_any_tool():
    assert check_tool_permission("hr_query", {}, _u("admin"))[0]
    assert check_tool_permission("brand_new_tool", {}, _u("admin"))[0]


def test_role_whitelist_is_orthogonal_not_inherited():
    assert "hr_query" not in TOOL_ROLE_ALLOW["manager"]
    assert "team_report" not in TOOL_ROLE_ALLOW["hr"]
