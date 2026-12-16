# -*- coding: utf-8 -*-
"""工具注册表（Tool Registry）：工具目录 / 角色白名单 / 参数策略 / 写属性 = 单一事实来源。

## 为什么需要它（三笔债之二：配置与代码耦合）

此前同一套工具清单散落在 4 个文件里：
  - `src/mcp_server/business_server.py`：`CORE_TOOLS` + 16 个 `@tool` 实现；
  - `src/authz/gateway.py`：`_BASE_TOOLS` / `_BUSINESS_TOOLS` / `TOOL_ROLE_ALLOW` / 写死的参数级规则
    （`if tool_name in ("hr_query","team_report") or "order" in tool_name`）；
  - `src/resume/guard.py`：`WRITE_TOOLS`（续跑写工具黑名单）；
  - `src/agent/subagents/registry.py`：`_DELEGATED_TOOL_NAMES`（工具归属哪个子智能体）。
加一个工具要改三四处，漏一处就是权限错配 / 文案失配 / 续跑风险 / 主智能体重复握工具。

## 现在

声明式资产 `src/registry/tools.json` 是唯一事实来源，所有消费方从本模块派生：
  - 网关 `TOOL_ROLE_ALLOW` / 参数级 `self_only` 判定 ← `roles` / `param_policy`
  - 业务 MCP 的 core 集合与只读注解 ← `core` / `read_only`
  - 续跑写工具黑名单 ← `non_idempotent`
  - 子智能体下放归属 ← `owner_subagent`
契约测试 `tests/test_tool_registry.py` 校验「注册表 ↔ 实际注册工具 ↔ 网关 ↔ 续跑 ↔ 子智能体」
全部一致；新增工具只改 JSON + 实现函数（装饰器注解从注册表取，不再手写第二份）。

安全口径：未登记的工具在网关按「角色白名单」fail-closed 拒绝（admin 通配 `*` 除外）；
角色只认 `roles` 里声明的四档（`user` 由网关按旧库口径归一为 `employee`）；`admin` 不写进
单条工具的角色列表，由 `admin_wildcard` 统一派生。
"""
from __future__ import annotations

import json
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from typing import Any, Dict, FrozenSet, List, Optional, Set, Tuple

_PATH = Path(__file__).with_name("tools.json")
SCHEMA_VERSION = "mingjian.tool_registry.v1"
VALID_PARAM_POLICIES = ("none", "self_only")


class ToolRegistryError(ValueError):
    """工具注册表资产非法（启动/导入即失败，不带病运行）。"""


@dataclass(frozen=True)
class ToolSpec:
    name: str
    server: str
    domain: str
    description: str
    read_only: bool
    non_idempotent: bool
    core: bool
    roles: FrozenSet[str]
    param_policy: str
    owner_subagent: Optional[str]


def _parse(raw: Dict[str, Any]) -> Dict[str, Any]:
    if not isinstance(raw, dict):
        raise ToolRegistryError("tools.json 顶层必须是对象")
    if raw.get("schema_version") != SCHEMA_VERSION:
        raise ToolRegistryError(
            f"schema_version 必须是 {SCHEMA_VERSION}（实际 {raw.get('schema_version')!r}）")
    roles = raw.get("roles")
    if not isinstance(roles, list) or not roles or any(not isinstance(r, str) or not r for r in roles):
        raise ToolRegistryError("roles 必须是非空字符串数组")
    role_set = set(roles)
    target_keys = raw.get("self_only_target_keys") or []
    if not isinstance(target_keys, list) or any(not isinstance(k, str) or not k for k in target_keys):
        raise ToolRegistryError("self_only_target_keys 必须是字符串数组")

    items = raw.get("tools")
    if not isinstance(items, list) or not items:
        raise ToolRegistryError("tools 必须是非空数组")
    specs: List[ToolSpec] = []
    seen: Set[str] = set()
    for i, it in enumerate(items):
        tag = f"tools[{i}]"
        if not isinstance(it, dict):
            raise ToolRegistryError(f"{tag} 必须是对象")
        name = str(it.get("name") or "").strip()
        if not name:
            raise ToolRegistryError(f"{tag}.name 不能为空")
        if name in seen:
            raise ToolRegistryError(f"工具名重复: {name}")
        seen.add(name)
        t_roles = it.get("roles")
        if not isinstance(t_roles, list) or not t_roles:
            raise ToolRegistryError(f"{name}.roles 必须是非空数组")
        bad = [r for r in t_roles if r not in role_set]
        if bad:
            raise ToolRegistryError(f"{name}.roles 含未声明角色: {bad}")
        if "admin" in t_roles:
            raise ToolRegistryError(
                f"{name}.roles 不应显式包含 admin（admin 由 admin_wildcard 统一通配）")
        policy = it.get("param_policy", "none")
        if policy not in VALID_PARAM_POLICIES:
            raise ToolRegistryError(f"{name}.param_policy 必须是 {VALID_PARAM_POLICIES}")
        for bkey in ("read_only", "non_idempotent", "core"):
            if bkey in it and not isinstance(it[bkey], bool):
                raise ToolRegistryError(f"{name}.{bkey} 必须是布尔值")
        owner = it.get("owner_subagent")
        if owner is not None and (not isinstance(owner, str) or not owner):
            raise ToolRegistryError(f"{name}.owner_subagent 必须是字符串或 null")
        specs.append(ToolSpec(
            name=name,
            server=str(it.get("server") or "platform"),
            domain=str(it.get("domain") or "general"),
            description=str(it.get("description") or ""),
            read_only=bool(it.get("read_only", True)),
            non_idempotent=bool(it.get("non_idempotent", False)),
            core=bool(it.get("core", False)),
            roles=frozenset(t_roles),
            param_policy=policy,
            owner_subagent=owner,
        ))
    if not any(s.core for s in specs) and any(s.server == "business" for s in specs):
        # 业务域可以没有 core 工具（MJ_MCP_TOOLSET=core 退化为空也不该静默），但显式提醒
        pass
    return {
        "roles": tuple(roles),
        "admin_wildcard": bool(raw.get("admin_wildcard", True)),
        "self_only_target_keys": tuple(target_keys),
        "tools": tuple(specs),
        "by_name": {s.name: s for s in specs},
    }


@lru_cache(maxsize=1)
def _catalog() -> Dict[str, Any]:
    raw = json.loads(_PATH.read_text(encoding="utf-8"))
    return _parse(raw)


def reload() -> None:
    """清缓存（测试/热更新用）。"""
    _catalog.cache_clear()


def all_tools() -> Tuple[ToolSpec, ...]:
    return _catalog()["tools"]


def tool_names() -> Set[str]:
    return set(_catalog()["by_name"])


def get_tool(name: str) -> Optional[ToolSpec]:
    return _catalog()["by_name"].get(name)


def require_tool(name: str) -> ToolSpec:
    spec = get_tool(name)
    if spec is None:
        raise ToolRegistryError(f"工具未登记到注册表: {name!r}（请先补 src/registry/tools.json）")
    return spec


def tool_role_allow() -> Dict[str, Set[str]]:
    """派生网关白名单：角色 → 允许工具集合；admin 按 admin_wildcard 得 {"*"}。"""
    cat = _catalog()
    out: Dict[str, Set[str]] = {}
    for role in cat["roles"]:
        if role == "admin" and cat["admin_wildcard"]:
            out[role] = {"*"}
        else:
            out[role] = {s.name for s in cat["tools"] if role in s.roles}
    return out


def tools_for_role(role: str) -> Set[str]:
    """未声明角色返回空集（fail-closed）。"""
    return set(tool_role_allow().get(str(role or "").strip(), set()))


def core_tool_names() -> Set[str]:
    """业务 MCP 的 core 子集（MJ_MCP_TOOLSET=core 时只注册这些）。"""
    return {s.name for s in all_tools() if s.core}


def business_tool_names() -> Set[str]:
    return {s.name for s in all_tools() if s.server == "business"}


def non_idempotent_tool_names() -> Set[str]:
    """续跑守卫的写工具黑名单（自动续跑命中即转人工）。"""
    return {s.name for s in all_tools() if s.non_idempotent}


def is_self_only(tool_name: str) -> bool:
    """参数级策略：该工具只能查当前用户自己的数据。"""
    spec = get_tool(tool_name)
    return bool(spec and spec.param_policy == "self_only")


def self_only_target_keys() -> Tuple[str, ...]:
    return tuple(_catalog()["self_only_target_keys"])


def annotations(tool_name: str) -> Dict[str, bool]:
    """MCP 工具注解（由 read_only 派生；未登记直接报错，防止漏登记静默上线）。"""
    spec = require_tool(tool_name)
    if spec.read_only:
        return {"readOnlyHint": True, "destructiveHint": False}
    return {"readOnlyHint": False, "destructiveHint": False, "idempotentHint": False}


def tools_by_owner() -> Dict[str, Set[str]]:
    """子智能体 → 归属工具集合（owner_subagent）。"""
    out: Dict[str, Set[str]] = {}
    for s in all_tools():
        if s.owner_subagent:
            out.setdefault(s.owner_subagent, set()).add(s.name)
    return out


def summary() -> Dict[str, Any]:
    """给 /health 或审计看的摘要（不含完整清单，只给计数与版本）。"""
    cat = _catalog()
    return {
        "schema_version": SCHEMA_VERSION,
        "tools": len(cat["tools"]),
        "business_tools": len(business_tool_names()),
        "core_tools": sorted(core_tool_names()),
        "write_guard_tools": sorted(non_idempotent_tool_names()),
        "roles": {r: len(v) for r, v in tool_role_allow().items()},
    }
