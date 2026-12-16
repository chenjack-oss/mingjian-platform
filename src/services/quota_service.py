# -*- coding: utf-8 -*-
"""配额状态计算（服务层，纯查询不抛异常）。

从 `src/api/quota.py` 抽出来的原因（服务层拆分 / 依赖方向）：
应用服务需要 `app_quota_state(app)` 生成配额快照，但 `api/quota.py` 是 HTTP 依赖层
（import fastapi/auth 依赖）——服务层不该反向依赖 API 层。这里只保留「按三层配额
计算 used/limit/remaining 视图」的纯逻辑；`api/quota.py` 的 `check_quota` 依赖与
`src/api/server.py` 的 `/v1/usage` 都从本模块取值（api/quota 继续 re-export 兼容旧导入）。
"""
from __future__ import annotations

from typing import Any, Dict, Optional

from src.config import settings
from src.db import repo

# 参与配额的两类用量（与 usage 表的 kind 对齐）
KINDS = ("message", "tool:internet_search")
_DIMENSIONS = (
    # (state 里的键, usage kind, 中文名)
    ("messages", "message", "消息数"),
    ("searches", "tool:internet_search", "检索数"),
)


def _resolve_limit(configured: Optional[int], default: int) -> tuple:
    """配置值 NULL → 继承平台默认；否则按显式值（含 0 = 不限制）。"""
    if configured is None:
        return int(default), "default"
    return int(configured), "configured"


def _bucket(used: int, limit: int, source: str, scope_source: str) -> Dict[str, Any]:
    limit = int(limit)
    used = int(used)
    unlimited = limit <= 0
    return {
        "used": used,
        "limit": limit,
        "source": scope_source if source == "configured" else "default",
        "remaining": None if unlimited else max(0, limit - used),
        "unlimited": unlimited,
    }


def quota_state(user: Dict[str, Any], tenant: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """配额快照（不抛异常）：个人层 + 可选租户层 + 可选应用层，用于 /v1/usage 展示与测试。"""
    if not isinstance(tenant, dict):       # 兼容直接调用 check_quota(user) 的老测试
        tenant = None
    uid = user["id"]
    today = repo.usage_today(uid, KINDS)
    state: Dict[str, Any] = {"user_id": uid, "user": {}, "org": None, "app": None}

    for key, kind, _label in _DIMENSIONS:
        limit, src = _resolve_limit(user.get(f"quota_{key}_per_day"),
                                    getattr(settings, f"quota_{key}_per_day"))
        state["user"][key] = _bucket(today[kind], limit, src, "user")

    org_id = (tenant or {}).get("org_id") or ""
    org = (tenant or {}).get("org") or {}
    if org_id and org:
        org_today = repo.usage_today_org(org_id, KINDS)
        bucket = {"org_id": org_id, "role": (tenant or {}).get("role") or ""}
        for key, kind, _label in _DIMENSIONS:
            limit, src = _resolve_limit(org.get(f"quota_{key}_per_day"),
                                        getattr(settings, f"org_quota_{key}_per_day"))
            bucket[key] = _bucket(org_today[kind], limit, src, "org")
        state["org"] = bucket

    # 第三层（D3-4）：应用配额（应用 Key 请求才有）。应用 Key 的 owner 个人配额不参与
    # 拦截（两本账：app 的消耗按 app 结算；个人配额只统计 app_id IS NULL 的消耗）。
    app = user.get("_app") if isinstance(user, dict) else None
    if isinstance(app, dict) and app.get("id"):
        app_today = repo.usage_today_app(app["id"], KINDS)
        abucket: Dict[str, Any] = {
            "app_id": app["id"], "name": app.get("name") or "",
            "key_id": app.get("key_id") or "",
        }
        for key, kind, _label in _DIMENSIONS:
            limit, src = _resolve_limit(app.get(f"quota_{key}_per_day"),
                                        getattr(settings, f"app_quota_{key}_per_day"))
            abucket[key] = _bucket(app_today[kind], limit, src, "app")
        state["app"] = abucket
    return state


def org_quota_state(org: Dict[str, Any]) -> Dict[str, Any]:
    """组织配额视图（不依赖请求用户）：configured（原始覆盖值）+ effective（生效值）+ today。"""
    org_id = org["id"]
    today = repo.usage_today_org(org_id, KINDS)
    out: Dict[str, Any] = {"org_id": org_id, "configured": {}, "effective": {},
                           "today": {"messages": int(today["message"]),
                                     "searches": int(today["tool:internet_search"])}}
    for key, kind, _label in _DIMENSIONS:
        configured = org.get(f"quota_{key}_per_day")
        default_limit = int(getattr(settings, f"org_quota_{key}_per_day"))
        limit, src = _resolve_limit(configured, default_limit)
        bucket = _bucket(today[kind], limit, src, "org")
        bucket["default_limit"] = default_limit
        out["configured"][f"{key}_per_day"] = configured
        out["effective"][key] = bucket
    return out


def app_quota_state(app: Dict[str, Any]) -> Dict[str, Any]:
    """应用配额视图（管理接口用）：configured / effective / today（UTC 日界）。"""
    app_id = app["id"]
    today = repo.usage_today_app(app_id, KINDS)
    out: Dict[str, Any] = {"app_id": app_id, "configured": {}, "effective": {},
                           "today": {"messages": int(today["message"]),
                                     "searches": int(today["tool:internet_search"])}}
    for key, kind, _label in _DIMENSIONS:
        configured = app.get(f"quota_{key}_per_day")
        default_limit = int(getattr(settings, f"app_quota_{key}_per_day"))
        limit, src = _resolve_limit(configured, default_limit)
        bucket = _bucket(today[kind], limit, src, "app")
        bucket["default_limit"] = default_limit
        out["configured"][f"{key}_per_day"] = configured
        out["effective"][key] = bucket
    return out
