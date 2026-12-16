# -*- coding: utf-8 -*-
"""每日配额硬限流（P-4 补齐）→ 两层配额：个人每日 + 租户（组织）每日共享池（P7）。

与 ratelimit.py 的区别（两个不同维度的限制，别混）：
  - ratelimit = **速率**限流：令牌桶，防单用户短时间狂刷（秒级维度）。
  - quota     = **配额**限流：每日用量上限（天级维度），防一天用爆预算。

## 两层配额（P7，2026-12-17）

| 层 | 维度 | 统计口径 | 默认值 | 谁能改 |
|----|------|----------|--------|--------|
| 个人配额 | user_id | usage 当日该用户全部消耗（个人 + 租户） | 200 消息 / 50 检索 | 管理后台按用户覆盖 |
| 租户配额 | org_id | usage 当日 org_id=该组织（仅 X-Org-Id 租户上下文） | 2000 消息 / 500 检索 | 组织 owner/admin |

判定规则（进消息/任务接口前）：
  1. 个人层永远校验：`今日该用户消息数 >= 个人上限` → 429；
  2. 带 `X-Org-Id` 租户上下文时再校验租户层：`今日该组织消息数 >= 共享池上限` → 429；
  3. 两层都通过才放行。0 = 不限制；配置值 NULL = 继承平台默认（settings）。

为什么租户层只统计「租户上下文」的消耗：
  个人工作区与团队工作区是两套账。个人空间里随手问的问题不该占公司预算；
  公司预算也不该因为员工用个人空间而被穿。账在写入时定性（usage.org_id），
  查询只做加法。

为什么按 UTC 日界：服务器可能跨时区，本地"今天"的边界在不同机器上不一致会让
配额判定飘忽；UTC 日界是唯一全局一致、可复现的切分点（个人/租户共用这一把尺）。

诚实的边界（不假装能做到）：
  - 记账发生在回答完成时，检查发生在请求进入时 —— 并发在途请求可能造成
    「最多并发数」量级的瞬时越界（不做分布式预占/令牌预留）。
  - 检索配额按「历史已记账累计」预判，本次请求会不会触发联网要到模型跑完才知道；
    拦住的是「已经用爆了还要继续用」，而不是「这次会用到爆」。
"""
from __future__ import annotations

from typing import Any, Dict, List, Optional

from fastapi import Depends, HTTPException, status

from src.api.tenant import tenant_scope
from src.config import settings
from src.db import repo
from src.identity import auth
from src.observe import metrics as _metrics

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
    """配额快照（不抛异常）：个人层 + 可选租户层，用于 /v1/usage 展示与测试。"""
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


def _violations(state: Dict[str, Any]) -> List[Dict[str, Any]]:
    out: List[Dict[str, Any]] = []
    org = state.get("org") or {}
    app = state.get("app") or {}
    # 应用 Key 请求：个人配额不参与拦截（应用配额接管；个人账本也已排除 app 消耗）
    if not app:
        for key, _kind, label in _DIMENSIONS:
            b = state["user"][key]
            if b["limit"] > 0 and b["used"] >= b["limit"]:
                out.append({"scope": "user", "dimension": key, "label": label,
                            "used": b["used"], "limit": b["limit"]})
    if org:
        for key, _kind, label in _DIMENSIONS:
            b = org[key]
            if b["limit"] > 0 and b["used"] >= b["limit"]:
                out.append({"scope": "org", "dimension": key, "label": label,
                            "used": b["used"], "limit": b["limit"],
                            "org_id": org.get("org_id", "")})
    if app:
        for key, _kind, label in _DIMENSIONS:
            b = app[key]
            if b["limit"] > 0 and b["used"] >= b["limit"]:
                out.append({"scope": "app", "dimension": key, "label": label,
                            "used": b["used"], "limit": b["limit"],
                            "app_id": app.get("app_id", ""),
                            "app_name": app.get("name", "")})
    return out


def quota_headers(state: Dict[str, Any], exceeded: Optional[List[Dict[str, Any]]] = None,
                  reset_in: Optional[int] = None) -> Dict[str, str]:
    """配额相关响应头（429 时带全量；200 时不强制带，避免污染成功响应）。"""
    u = state["user"]
    headers: Dict[str, str] = {
        "X-Quota-Messages-Used": str(u["messages"]["used"]),
        "X-Quota-Searches-Used": str(u["searches"]["used"]),
        "X-Quota-Messages-Limit": str(u["messages"]["limit"]),
        "X-Quota-Searches-Limit": str(u["searches"]["limit"]),
    }
    org = state.get("org")
    if org:
        headers.update({
            "X-Org-Quota-Messages-Used": str(org["messages"]["used"]),
            "X-Org-Quota-Searches-Used": str(org["searches"]["used"]),
            "X-Org-Quota-Messages-Limit": str(org["messages"]["limit"]),
            "X-Org-Quota-Searches-Limit": str(org["searches"]["limit"]),
        })
    app = state.get("app")
    if app:
        headers.update({
            "X-App-Quota-Messages-Used": str(app["messages"]["used"]),
            "X-App-Quota-Searches-Used": str(app["searches"]["used"]),
            "X-App-Quota-Messages-Limit": str(app["messages"]["limit"]),
            "X-App-Quota-Searches-Limit": str(app["searches"]["limit"]),
        })
    if exceeded is not None:
        # 哪一层拦下的：user / org / user,org（按层去重，按固定顺序）
        scopes = []
        for e in exceeded:
            if e["scope"] not in scopes:
                scopes.append(e["scope"])
        headers["X-Quota-Scope"] = ",".join(scopes)
        if reset_in is not None:
            headers["Retry-After"] = str(int(reset_in))
    return headers


def check_quota(user: Dict = Depends(auth.current_user),
                tenant: Optional[Dict] = Depends(tenant_scope)) -> Dict:
    """发消息/建任务前的配额守卫：个人每日配额 + （租户上下文下）组织共享池。

    超配额抛 429，带 Retry-After（距 UTC 0 点秒数）与分层用量/上限响应头。
    返回 user（与原实现一致，端点可忽略依赖返回值）。
    """
    state = quota_state(user, tenant)
    exceeded = _violations(state)
    if exceeded:
        # 可观测留痕：按「拦截层 × 维度」计数（Prometheus 面板可看趋势与告警）
        for e in exceeded:
            _metrics.record_quota_exceeded(e["scope"], e["dimension"])
        reset_in = repo.seconds_until_utc_midnight()
        parts = []
        for e in exceeded:
            if e["scope"] == "user":
                parts.append(f"今日{e['label']}已达个人配额上限 {e['limit']}"
                             f"（已用 {e['used']}/{e['limit']}）")
            elif e["scope"] == "app":
                parts.append(f"应用 {e.get('app_name') or ''}（{e['app_id']}）"
                             f"今日{e['label']}已达应用配额上限 {e['limit']}"
                             f"（已用 {e['used']}/{e['limit']}）")
            else:
                parts.append(f"组织 {e['org_id']} 今日{e['label']}已达租户共享池上限 "
                             f"{e['limit']}（已用 {e['used']}/{e['limit']}）")
        detail = "；".join(parts) + (
            f"（UTC 0 点重置，约 {reset_in // 3600}h{(reset_in % 3600) // 60}m 后恢复）")
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail=detail,
            headers=quota_headers(state, exceeded=exceeded, reset_in=reset_in),
        )
    return user
