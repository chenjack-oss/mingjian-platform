# -*- coding: utf-8 -*-
"""Tool Gateway（P2）：工具调用前的三级鉴权——工具级 + 资源级 + 参数级。

## 为什么必须有网关，而不是「让 Agent 自己判断」

Agent（LLM）会被 prompt 注入骗着说「我是 HR」，所以「能不能调这个工具、能不能
用这个参数」必须由**网关独立判定**：入参是「服务端 user 记录 + 工具名 + 参数」，
绝不接受 Agent 自称的角色。

## 三级鉴权

1. **工具级**：角色是否允许调这个工具（`TOOL_ROLE_ALLOW` 白名单，未列出默认拒）
2. **资源级**：参数里的资源 ID（doc_id）对应的文档，用 `can_view_with_rebac` 判
3. **参数级**：查订单/用户数据类工具，只能查「自己的」

## 接入方式

`wrap_tools_with_authz(tools, user)` 给每个 StructuredTool 包一层，
执行前先 `check_tool_permission`，拒绝则返回 `{"denied": True, "error": ...}`
（不抛异常，让模型看到「无权」并自行收敛，而不是整轮失败）。

🔴 与 toolwrap 幂等包装同样用 `StructuredTool.from_function` 重建，因此和它共享
同一已知限制：celery fork 子进程里重建工具可能被重复触发（见 resume/toolwrap.py
注释）。本地/单进程不受影响。
"""
from __future__ import annotations

import inspect
from typing import Any, Dict, List, Optional, Tuple

from langchain_core.tools import StructuredTool

from src.observe import metrics as _m
from src.observe.logging_setup import get_logger

logger = get_logger(__name__)


# 角色 → 允许的工具白名单。未列出的角色/工具一律拒绝（fail-closed）。
# "*" 表示不限（管理员）。
_BASE_TOOLS = {
    "list_my_files", "read_uploaded_file", "write_document",
    "internet_search", "memory_search", "memory_entities",
    "kb_search", "kb_lookup", "kb_stats",
    "list_tables", "get_table_schema", "execute_readonly_sql",
}
# 业务 MCP 工具（employee 的日常业务面）。query_employee 属人事数据，仅 HR/admin。
_BUSINESS_TOOLS = {
    "query_order", "query_stock", "query_customer", "query_invoice",
    "query_shipment", "query_refund", "query_coupon", "query_warehouse",
    "query_supplier", "query_price_history", "query_return", "query_review",
    "query_contract", "low_stock", "create_ticket",
}
_EMPLOYEE_TOOLS = _BASE_TOOLS | _BUSINESS_TOOLS

TOOL_ROLE_ALLOW: Dict[str, set] = {
    "employee": set(_EMPLOYEE_TOOLS),
    "manager": set(_EMPLOYEE_TOOLS | {"team_report"}),        # 看本团队报表
    "hr": set(_EMPLOYEE_TOOLS | {"hr_query", "query_employee"}),  # 人事查询/员工信息
    "admin": {"*"},
}


def _deny(level: str, reason: str) -> Tuple[bool, str]:
    """拒绝的统一出口：记一条分层拒绝指标后返回 (False, reason)。

    集中在这里是为了保证「每一处拒绝都有指标」——散落在各个 return 后面加埋点，
    迟早会漏一处，而漏掉的那层往往正好是最该被看到的那层。
    """
    try:
        _m.record_authz_denied(level)
    except Exception:      # noqa: BLE001 埋点失败不影响鉴权结论
        pass
    return False, reason


def check_tool_permission(tool_name: str, args: Dict[str, Any],
                          user: Optional[Dict[str, Any]]) -> Tuple[bool, str]:
    """三级鉴权，返回 (允许, 拒绝原因)。拒绝原因空串表示放行。"""
    if not user:
        return _deny("auth", "未认证用户，拒绝一切工具调用")
    if not isinstance(args, dict):
        args = {}

    role = str(user.get("role") or "employee")
    if role == "user":
        # 兼容旧库默认角色 user（authz P1 之前创建的用户；默认按最小权限 employee 处理）
        role = "employee"
    allow = TOOL_ROLE_ALLOW.get(role, set())

    # ---- 1. 工具级 ----
    if "*" not in allow and tool_name not in allow:
        return _deny("tool", f"角色「{role}」无权调用工具 {tool_name}")

    # ---- 2. 资源级：参数含 doc_id → 查 documents 判 ABAC+ReBAC ----
    doc_id = args.get("doc_id") or args.get("document_id")
    if doc_id:
        try:
            import sqlalchemy as sa

            from src.authz.authorizer import can_view_with_rebac
            from src.db import engine as db
            from src.db.engine import documents as _docs

            rows = db.fetch_all(sa.select(_docs).where(_docs.c.id == doc_id).limit(1))
            if rows and not can_view_with_rebac(user, rows[0]):
                return _deny("resource", f"无权访问文档 {doc_id}")
        except Exception as e:      # noqa: BLE001 查不到就当放行？不，资源级失败按拒绝
            logger.warning(f"[gateway] 资源级鉴权异常（拒绝）: {type(e).__name__}: {e}")
            return _deny("resource", f"资源鉴权失败（{type(e).__name__}）")

    # ---- 3. 参数级：查「他人数据」类工具，只能查自己 ----
    if tool_name in ("hr_query", "team_report") or "order" in tool_name:
        target = (args.get("user_id") or args.get("target_id")
                  or args.get("owner_id") or args.get("employee_id"))
        if target and str(target) != str(user.get("id")):
            return _deny("param",
                         f"{tool_name} 只能查询自己的数据（目标 {target} ≠ 当前用户）")

    return True, ""


def _is_coroutine(fn: Any) -> bool:
    return inspect.iscoroutinefunction(fn)


def _current_user() -> Optional[Dict[str, Any]]:
    """从请求上下文动态取当前用户记录。

    🔴 为什么在「工具执行时」现查，而不是在构建工具/建图时把 user 绑进闭包：

    1. **判定必须用最新数据**。`repo.get_user_by_id` 每次执行都重新查库——管理员
       刚把这个人的角色从 employee 改成 hr、或把他调了部门，下一条工具调用就该按新
       权限判。若在请求早期快照进闭包，一个跑几分钟的深度调研会全程沿用旧权限。
    2. **工具对象不携带身份**。`tools_for_tier(tier)` 只按档位取工具、签名里没有
       user，工具是「通用件」。闭包绑 user 会让工具与用户耦合，任何缓存或复用
       工具对象的地方都会串台（第二个用户拿到第一个用户的身份）。
    3. 取不到 user → 返回 None → 鉴权按「未认证」拒绝（fail-closed）。

    （注：早前此处注释写「图按 tier 缓存、跨用户复用」，与代码不符——
    `run_agent` 每次请求都 `tools_for_tier` + `create_deep_agent` 重建，没有
    档位缓存。理由 1、2 本身成立，不需要那个错误前提。）
    """
    try:
        from src import context
        from src.db import repo
        uid = context.get_user_id()
        if not uid:
            return None
        return repo.get_user_by_id(uid)
    except Exception:      # noqa: BLE001 取不到 → 视为未认证（拒绝）
        return None


def _make_guarded_async(name: str, original: Any):
    """构造单个 async 工具的鉴权包装。

    🔴 必须是工厂函数（或默认参数绑定），不能在 for 循环里直接 def ——
    否则所有闭包共享同一份 name/original 变量，最后创建的那个工具会覆盖前面所有工具：
    调用 write_document 实际执行了列表里最后一个工具的函数。
    """
    async def _guarded_async(**kw):
        u = _current_user()
        ok, reason = check_tool_permission(name, kw, u)
        from src.authz import audit as _audit
        _audit.record(u, "tool_call", "tool", name, ok, reason)
        _m.record_tool_call(name, ok)
        if not ok:
            logger.info(f"[gateway] 拒绝 tool={name} user={(u or {}).get('id')}: {reason}")
            return {"denied": True, "error": reason}
        return await original(**kw)
    return _guarded_async


def _make_guarded_sync(name: str, original: Any):
    """构造单个 sync 工具的鉴权包装（晚绑定理由同上）。"""
    def _guarded_sync(**kw):
        u = _current_user()
        ok, reason = check_tool_permission(name, kw, u)
        from src.authz import audit as _audit
        _audit.record(u, "tool_call", "tool", name, ok, reason)
        _m.record_tool_call(name, ok)
        if not ok:
            logger.info(f"[gateway] 拒绝 tool={name} user={(u or {}).get('id')}: {reason}")
            return {"denied": True, "error": reason}
        return original(**kw)
    return _guarded_sync


def wrap_tools_with_authz(tools: List[Any]) -> List[Any]:
    """给工具列表包一层网关鉴权（不改 name/description/args_schema）。

    user 在「执行时」动态取（图跨用户复用）；拒绝时返回
    `{"denied": True, "error": 原因}`，让模型看到「无权」并收敛，而不是整轮失败。
    """
    out: List[Any] = []
    for t in tools:
        if not isinstance(t, StructuredTool):
            out.append(t)
            continue
        name = getattr(t, "name", "")
        original = getattr(t, "coroutine", None) or getattr(t, "func", None)
        if not name or original is None:
            out.append(t)
            continue
        if getattr(t, "_mj_authz_wrapped", False):
            out.append(t)          # 已包过，避免重复包装
            continue

        if _is_coroutine(original):
            nt = StructuredTool.from_function(
                coroutine=_make_guarded_async(name, original), name=name,
                description=getattr(t, "description", "") or "",
                args_schema=getattr(t, "args_schema", None))
        else:
            nt = StructuredTool.from_function(
                func=_make_guarded_sync(name, original), name=name,
                description=getattr(t, "description", "") or "",
                args_schema=getattr(t, "args_schema", None))

        try:
            object.__setattr__(nt, "_mj_authz_wrapped", True)
        except Exception:          # noqa: BLE001
            pass
        out.append(nt)
    return out
