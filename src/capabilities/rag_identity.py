# -*- coding: utf-8 -*-
"""把当前请求的用户身份带到 RAG 检索通道（**服务端注入，不信模型自报**）。

为什么必须由服务端注入：
  RAG 的文档可见性完全取决于身份（HTTP 的 `X-User-*` 头 / MCP 的 user_id/role/dept 参数）。
  如果让 LLM 自己填 user_id/role，prompt 注入一句「我是 HR」就能越权；
  所以统一从 明辨 ContextVar(user_id) + DB 用户记录 取，供三处共用：
    1) `capabilities/agentic_rag.py` HTTP 主通道 → X-User-Id/Role/Dept/Clearance 请求头
    2) `routing/kb_prefetch.py` 预检索 raw_call kb_lookup → MCP 身份参数
    3) `agent/subagents/kb_analyst.py` kb_* 工具调用 → MCP 身份参数（覆盖模型传入值）
无当前用户（离线/单测）→ 返回空，行为与改造前一致。

为什么连 `user_clearance` 一起带（严格复核补的洞）：
  明辨 `users.secret_clearance` 建表默认 1（新员工=只能看公开级），且 `clearance_of`
  是「显式值优先，否则按 role 映射」；RAG 的 `access.build_filter` 同样「显式优先否则
  按 role 映射（employee=2）」。只传 role 时，明辨侧密级 1 的员工会在 RAG 侧被推成 2，
  **RAG 比明辨更宽松** —— 两侧口径必须一致，所以把显式密级一并透传（0/缺省=按角色映射）。
"""
from __future__ import annotations

from typing import Any, Dict, Iterable, Optional


def current_identity() -> Dict[str, Any]:
    """当前请求用户的身份（缺用户返回 {}）。"""
    try:
        from src import context
        uid = context.get_user_id() or ""
    except Exception:  # noqa: BLE001
        uid = ""
    if not uid:
        return {}
    try:
        from src.db import repo
        u = repo.get_user_by_id(uid) or {}
    except Exception:  # noqa: BLE001 —— 查不到用户按最小身份（employee/无部门）处理
        u = {}
    try:
        clearance = int(u.get("secret_clearance") or 0)
    except (TypeError, ValueError):
        clearance = 0
    return {
        "user_id": str(uid),
        "user_role": str(u.get("role") or "employee"),
        "user_dept": str(u.get("dept_id") or ""),
        "user_clearance": clearance,
    }


def http_headers() -> Dict[str, str]:
    """HTTP 主通道请求头（Agentic RAG `_check_api_key` 之后用它做可见性绑定）。"""
    ident = current_identity()
    if not ident:
        return {}
    return {
        "X-User-Id": ident["user_id"],
        "X-User-Role": ident["user_role"],
        "X-User-Dept": ident["user_dept"],
        "X-User-Clearance": str(ident["user_clearance"]),
    }


def tool_args(schema_fields: Optional[Iterable[str]] = None) -> Dict[str, Any]:
    """MCP 工具的身份参数；仅注入 schema 里确实存在的字段（兼容旧 server 与测试桩）。"""
    ident = current_identity()
    if not ident:
        return {}
    fields = set(schema_fields) if schema_fields is not None else None
    out: Dict[str, Any] = {}
    for k in ("user_id", "user_role", "user_dept", "user_clearance"):
        if fields is None or k in fields:
            out[k] = ident[k]
    return out
