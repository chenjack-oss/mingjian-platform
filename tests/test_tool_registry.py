# -*- coding: utf-8 -*-
"""工具注册表（三笔债之二：配置与代码解耦）的契约与单一事实来源守卫。

`src/registry/tools.json` 是工具目录 / 角色白名单 / 参数策略 / 写属性的唯一事实来源：
  - 网关 `TOOL_ROLE_ALLOW` 与参数级 `self_only` ← 注册表
  - 业务 MCP `CORE_TOOLS` 与只读注解 ← 注册表（且实际注册的工具集合必须与注册表一致）
  - 续跑 `WRITE_TOOLS` ← 注册表 `non_idempotent`
  - 子智能体下放归属 ← 注册表 `owner_subagent`
这些测试保证「改一处」真的只改一处：任何消费方重新手写清单 / 加了工具漏登记都会红。
"""
import asyncio
import json

import pytest

from src.registry import tool_registry as R
from src.registry.tool_registry import ToolRegistryError, _parse


def _raw():
    return json.loads((R._PATH).read_text(encoding="utf-8"))


def test_registry_asset_schema_counts_and_validation():
    tools = R.all_tools()
    names = [t.name for t in tools]
    assert len(tools) == 30 and len(set(names)) == 30
    assert len(R.business_tool_names()) == 16
    assert R.core_tool_names() == {"query_order", "query_stock", "create_ticket"}
    assert R.non_idempotent_tool_names() == {"create_ticket"}

    allow = R.tool_role_allow()
    assert set(allow) == {"employee", "manager", "hr", "admin"}
    # 与拆分前的白名单完全一致：employee 27 / manager 28 / hr 29 / admin 通配
    assert len(allow["employee"]) == 27 and len(allow["manager"]) == 28 and len(allow["hr"]) == 29
    assert allow["admin"] == {"*"}
    assert "hr_query" not in allow["employee"] and "team_report" not in allow["employee"]
    assert "query_employee" not in allow["employee"] and "query_employee" in allow["hr"]
    assert "team_report" in allow["manager"] and "team_report" not in allow["hr"]
    assert "hr_query" in allow["hr"] and "hr_query" not in allow["manager"]
    assert R.tools_for_role("nope") == set()

    # self_only 策略：HR/报表现有工具 + order 类（与旧网关硬编码规则效果一致）
    assert R.is_self_only("hr_query") and R.is_self_only("team_report")
    assert R.is_self_only("query_order") and not R.is_self_only("query_stock")
    assert not R.is_self_only("unknown_tool")
    assert "target_id" in R.self_only_target_keys() and "user_id" in R.self_only_target_keys()

    # 注解由 read_only 派生：未登记工具直接报错（漏登记不能静默上线）
    assert R.annotations("query_order") == {"readOnlyHint": True, "destructiveHint": False}
    ct = R.annotations("create_ticket")
    assert ct["readOnlyHint"] is False and ct["idempotentHint"] is False
    with pytest.raises(ToolRegistryError):
        R.annotations("not_in_registry")

    # 注册表校验：坏资产在导入/加载期直接失败
    bad_cases = []
    raw = _raw(); raw["schema_version"] = "v0"; bad_cases.append(raw)
    raw = _raw(); raw["tools"][0]["roles"] = ["nobody"]; bad_cases.append(raw)
    raw = _raw(); raw["tools"][0]["roles"] = ["admin"]; bad_cases.append(raw)
    raw = _raw(); raw["tools"][0]["param_policy"] = "wild"; bad_cases.append(raw)
    raw = _raw(); raw["tools"][0]["read_only"] = "yes"; bad_cases.append(raw)
    raw = _raw(); raw["tools"].append(dict(raw["tools"][0])); bad_cases.append(raw)
    for b in bad_cases:
        with pytest.raises(ToolRegistryError):
            _parse(b)
    # 合法最小资产可解析
    ok = _parse(_raw())
    assert len(ok["tools"]) == 30


def test_registry_is_single_source_for_all_consumers():
    from pathlib import Path

    from src.agent.subagents import registry as sub_reg
    from src.authz import gateway as gw
    from src.mcp_server import business_server as bs
    from src.resume import guard

    # 1) 网关白名单 = 注册表派生；源码里不再第二份手写集合
    assert gw.TOOL_ROLE_ALLOW == R.tool_role_allow()
    gw_src = Path(gw.__file__).read_text(encoding="utf-8")
    assert "_BASE_TOOLS" not in gw_src and "_BUSINESS_TOOLS" not in gw_src
    assert '"query_order"' not in gw_src and '"hr_query"' not in gw_src
    # 2) 业务 MCP：core 集合与注解从注册表派生，源码里不再手写 annotations
    assert set(bs.CORE_TOOLS) == R.core_tool_names() == {"query_order", "query_stock", "create_ticket"}
    bs_src = Path(bs.__file__).read_text(encoding="utf-8")
    assert "readOnlyHint" not in bs_src and 'CORE_TOOLS = {"' not in bs_src
    # 3) 续跑写工具黑名单
    assert guard.WRITE_TOOLS == R.non_idempotent_tool_names() == {"create_ticket"}
    guard_src = Path(guard.__file__).read_text(encoding="utf-8")
    assert 'WRITE_TOOLS = {"create_ticket"}' not in guard_src
    # 4) 子智能体下放归属
    assert sub_reg._DELEGATED_TOOL_NAMES == R.tools_by_owner()
    assert sub_reg.delegated_tool_names("research") == {
        "list_tables", "get_table_schema", "execute_readonly_sql",
        "internet_search", "write_document",
    }
    assert sub_reg.delegated_tool_names("rag") == set()
    assert sub_reg.delegated_tool_prefixes("rag") == ["kb_"]
    assert sub_reg.delegated_tool_prefixes("research") == ["kb_"]


def test_business_mcp_registered_tools_match_registry():
    from src.mcp_server import business_server as bs

    tools = asyncio.run(bs._server.list_tools())
    names = {t.name for t in tools}
    assert names == R.business_tool_names(), names ^ R.business_tool_names()
    for t in tools:
        spec = R.require_tool(t.name)
        assert spec.server == "business"
        ann = t.annotations
        assert bool(ann.read_only_hint) is spec.read_only, t.name
        assert bool(ann.destructive_hint) is False
        if not spec.read_only:
            assert bool(ann.idempotent_hint) is False


def test_gateway_uses_registry_for_role_and_param_policy():
    from src.authz import check_tool_permission

    def u(uid, role):
        return {"id": uid, "role": role, "dept_id": "d_ai"}

    # 角色级（与拆分前行为一致；user 归一为 employee）
    assert check_tool_permission("query_order", {}, u("u1", "employee"))[0]
    assert check_tool_permission("query_order", {}, u("u1", "user"))[0]
    assert not check_tool_permission("query_employee", {}, u("u1", "employee"))[0]
    assert check_tool_permission("query_employee", {}, u("h1", "hr"))[0]
    assert not check_tool_permission("hr_query", {}, u("u1", "employee"))[0]
    assert check_tool_permission("hr_query", {}, u("h1", "hr"))[0]
    assert check_tool_permission("team_report", {}, u("m1", "manager"))[0]
    assert not check_tool_permission("team_report", {}, u("h1", "hr"))[0]
    assert check_tool_permission("anything_unregistered", {}, u("a1", "admin"))[0]
    assert not check_tool_permission("anything_unregistered", {}, u("u1", "employee"))[0]
    assert not check_tool_permission("query_order", {}, u("u1", "ghost_role"))[0]

    # 参数级 self_only 来自注册表：目标不是自己 → param 层拒绝；是自己 → 放行
    ok, why = check_tool_permission("query_order", {"user_id": "u2"}, u("u1", "employee"))
    assert not ok and "只能查询自己的数据" in why
    assert check_tool_permission("query_order", {"user_id": "u1"}, u("u1", "employee"))[0]
    ok, why = check_tool_permission("hr_query", {"target_id": "u2"}, u("h1", "hr"))
    assert not ok and "只能查询自己的数据" in why
    assert check_tool_permission("hr_query", {"target_id": "h1"}, u("h1", "hr"))[0]
    # 未标 self_only 的工具不做参数级拦截
    assert check_tool_permission("query_stock", {"user_id": "u2"}, u("u1", "employee"))[0]


def test_new_tool_takes_effect_from_registry_data_alone(monkeypatch):
    """改数据即可让新工具在网关/续跑/注解全部生效 —— 不再改代码里的三份清单。"""
    raw = _raw()
    raw["tools"].append({
        "name": "query_budget", "server": "business", "domain": "finance",
        "description": "查询部门预算", "read_only": False, "non_idempotent": True,
        "core": False, "roles": ["manager"], "param_policy": "self_only",
        "owner_subagent": None,
    })
    custom = _parse(raw)
    monkeypatch.setattr(R, "_catalog", lambda: custom)

    from src.authz import check_tool_permission

    def u(uid, role):
        return {"id": uid, "role": role, "dept_id": "d_fin"}

    assert check_tool_permission("query_budget", {}, u("m1", "manager"))[0]
    assert not check_tool_permission("query_budget", {}, u("u1", "employee"))[0]
    ok, why = check_tool_permission("query_budget", {"owner_id": "u2"}, u("m1", "manager"))
    assert not ok and "只能查询自己的数据" in why
    assert "query_budget" in R.tool_role_allow()["manager"]
    assert "query_budget" in R.non_idempotent_tool_names()
    assert R.annotations("query_budget")["readOnlyHint"] is False
    assert R.business_tool_names() >= {"query_budget"}
