# -*- coding: utf-8 -*-
"""审计查询服务（服务层拆分第四刀）：用户审计日志视图 + 内容闸门拦截审计视图。

权限口径（P-4）：
  - `/v1/audit` 默认只返回当前用户的记录；管理员传 `all=1` 查全平台；
  - 普通用户显式传 `all=1` → 403「仅管理员可查看全部审计日志」（不静默降级成只看自己，
    否则调用方会误以为看到了全部日志）。
  - 内容闸门审计只读、仅管理员可见（路由侧 require_admin），`limit` 收敛 1~500。
"""
from __future__ import annotations

from typing import Any, Dict, Optional

from src.db import repo
from src.services.errors import ForbiddenError


def list_audit(user: Dict[str, Any], limit: int = 200, action: Optional[str] = None,
               all_users: int = 0) -> Dict[str, Any]:
    """查询审计日志（scope=self 只看本人；all_users 非 0 时仅管理员可查全量）。"""
    if all_users:
        if (user.get("role") or "") != "admin":
            raise ForbiddenError("仅管理员可查看全部审计日志")
        rows = repo.list_audit(user_id=None, limit=limit, action=action)
        return {"count": len(rows), "audit": rows, "scope": "all"}
    rows = repo.list_audit(user_id=user["id"], limit=limit, action=action)
    return {"count": len(rows), "audit": rows, "scope": "self"}


def content_blocked(limit: int = 50) -> Dict[str, Any]:
    """最近的闸门拦截记录（content_blocked：direction / reason / hits，无原文）。"""
    rows = repo.list_audit(action="content_blocked", limit=min(max(limit, 1), 500))
    return {"count": len(rows), "items": rows}
