# -*- coding: utf-8 -*-
"""企业权限判定（P1）：服务端独立证明「用户能否访问资源」。

## 信任边界（整个权限体系的前提）

**不信 Agent 自称的角色**——只用「服务端从 DB 查到的 user + resource」做判定。
Agent 只能「请求」，不能「授权」。LLM 会被 prompt 注入骗着说「我是 HR」，
所以鉴权入参永远是「服务端解出的 user 记录 + 资源记录」，绝不接受 Agent 的身份声明。

## P1 覆盖范围

- ABAC：owner / 公开 / 同部门 + 密级 / HR 跨部门（本模块）
- ReBAC：「上级看下级」（`is_manager_of`，实时遍历 reports_to 链）
- 检索 AC 前置过滤、Tool Gateway 三级鉴权 → P2/P3 接入，本模块只提供「判定原语」
"""
from __future__ import annotations

from typing import Any, Dict, Optional

# 角色 → 密级上限（1 公开 / 2 部门内 / 3 机密）
ROLE_CLEARANCE: Dict[str, int] = {
    "employee": 2,
    "manager": 3,
    "hr": 3,
    "admin": 3,
}


def clearance_of(user: Optional[Dict[str, Any]]) -> int:
    """用户的密级上限：显式 secret_clearance 优先，否则按 role 映射，兜底 1（公开）。"""
    if not user:
        return 1
    raw = user.get("secret_clearance")
    if raw is not None:
        try:
            return int(raw)
        except (TypeError, ValueError):
            pass
    role = str(user.get("role") or "employee").strip()
    if role == "user":
        # 兼容旧库默认角色 user：与 Tool Gateway（gateway.check_tool_permission）同口径，
        # 按最小权限 employee 处理（此前这里落到兜底 1=公开，工具权限=employee 但密级=1，两处不一致）
        role = "employee"
    return ROLE_CLEARANCE.get(role, 1)


def can_access(user: Optional[Dict[str, Any]],
               doc: Optional[Dict[str, Any]]) -> bool:
    """判定 user 能否访问 doc（P1 基础 ABAC）。任一规则满足即放行：

    1. **owner**：doc.owner_id == user.id
    2. **公开**：doc.secret_level <= 1
    3. **同部门 + 密级达标**：doc.dept_id == user.dept_id 且密级 <= 用户上限
    4. **HR/管理员跨部门**：role ∈ {hr, admin} 且密级 <= 用户上限
    """
    if not user or not doc:
        return False

    uid = user.get("id")
    if uid and doc.get("owner_id") and doc["owner_id"] == uid:
        return True

    try:
        level = int(doc.get("secret_level") or 1)
    except (TypeError, ValueError):
        level = 1
    if level <= 1:
        return True

    dept = doc.get("dept_id")
    if dept and dept == user.get("dept_id") and level <= clearance_of(user):
        return True

    if str(user.get("role") or "") in ("hr", "admin") and level <= clearance_of(user):
        return True

    return False


def is_manager_of(user_id: str, target_id: str, max_depth: int = 6) -> bool:
    """ReBAC：user_id 是否 target_id 的「上级」。

    P4：改为「查用户的下级集合」——集合来自 Redis 缓存（未命中则实时 BFS 回填），
    判定退化为 O(1) 的 set 成员检查，支撑「每次工具调用都判权限」的高频场景。
    🔴 max_depth：BFS 深度上限，防脏数据成环死循环。
    """
    if not user_id or not target_id or user_id == target_id:
        return False
    from src.authz.rebac_cache import downstream_ids
    return str(target_id) in downstream_ids(str(user_id), max_depth)


def can_view_with_rebac(user: Optional[Dict[str, Any]],
                        doc: Optional[Dict[str, Any]]) -> bool:
    """在 can_access 基础上叠加 ReBAC：文档 owner 的上级也能看（受密级约束）。

    「张三能看李四的文档」= ABAC 通过 OR (张三 is_manager_of 李四 AND 密级达标)。
    """
    if can_access(user, doc):
        return True
    if not user or not doc:
        return False
    owner = doc.get("owner_id")
    if not owner:
        return False
    try:
        level = int(doc.get("secret_level") or 1)
    except (TypeError, ValueError):
        level = 1
    if level > clearance_of(user):
        return False
    return is_manager_of(str(user.get("id") or ""), str(owner))
