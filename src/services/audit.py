# -*- coding: utf-8 -*-
"""审计公共出口：管理员动作 / 用户动作统一写 audit 表，不在各路由里复制粘贴。"""
from __future__ import annotations

from typing import Optional

from src.db import repo


def admin_audit(action: str, target: str, detail: str = "") -> None:
    """管理员令牌操作的审计：actor 取任一活跃管理员，detail 注 by=admin。"""
    actor = repo.any_active_admin_id()
    if actor:
        repo.add_audit(actor, action, target=target, detail=f"by=admin; {detail}")


def user_audit(user_id: str, action: str, target: Optional[str] = None,
               detail: Optional[str] = None) -> None:
    """以某个用户为 actor 的业务审计（用户管理、组织、部门等）。"""
    repo.add_audit(user_id, action, target=target, detail=detail)
