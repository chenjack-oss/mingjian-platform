# -*- coding: utf-8 -*-
"""权限审计（P3）：每次鉴权决策落一条日志。

为什么审计是「企业级」门槛：出事能回答「谁看了什么、谁被拒了为什么」，
合规能举证。审计**失败不抛**——审计是旁路，绝不能阻断主链路。
"""
from __future__ import annotations

from typing import Any, Dict, List, Optional


def record(user: Optional[Dict[str, Any]], action: str, resource_type: str,
           resource_id: str, decision: bool, reason: str = "") -> None:
    """写一条权限审计。decision=True → allow，False → deny。失败静默。"""
    try:
        from src.db import engine as db
        from src.db.engine import audit_logs as _al

        u = user or {}
        db.execute(_al.insert().values(
            org_id=u.get("org_id") or None,
            user_id=u.get("id") or "",
            role=str(u.get("role") or ""),
            action=action,
            resource_type=resource_type,
            resource_id=str(resource_id or "")[:128],
            decision="allow" if decision else "deny",
            reason=str(reason or "")[:256],
        ))
    except Exception:      # noqa: BLE001 审计失败不影响主链路
        pass


def list_for(org_id: str = "", limit: int = 100) -> List[Dict[str, Any]]:
    """查审计日志（按 org 过滤，时间倒序）。供「审计查询」接口/排障用。"""
    try:
        import sqlalchemy as sa

        from src.db import engine as db
        from src.db.engine import audit_logs as _al

        stmt = sa.select(_al).order_by(_al.c.created_at.desc()).limit(limit)
        if org_id:
            stmt = stmt.where(_al.c.org_id == org_id)
        return db.fetch_all(stmt)
    except Exception:      # noqa: BLE001
        return []
