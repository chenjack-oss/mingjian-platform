# -*- coding: utf-8 -*-
"""用量与成本服务（服务层拆分第四刀）：/v1/me 摘要、/v1/usage 快照、/v1/cost 成本核算。

原则（P-4）：token 是事实，单价是配置 —— 两者分离。未配置单价（=0）时只报 token 数，
cost 为 null，绝不编造金额。
"""
from __future__ import annotations

from typing import Any, Dict

from src.config import settings
from src.db import repo
from src.services.quota_service import quota_state


def summary(user_id: str) -> Dict[str, Any]:
    """按 kind 聚合的累计用量（/v1/me 用）。"""
    return repo.usage_summary(user_id)


def usage_view(user: Dict[str, Any], tenant: Dict[str, Any]) -> Dict[str, Any]:
    """累计用量 + 当日配额快照（个人层 + 可选租户层 + 应用 Key 时的应用层）。"""
    summary_ = repo.usage_summary(user["id"])
    state = quota_state(user, tenant)
    u = state["user"]
    return {
        "user_id": user["id"],
        "summary": summary_,
        "quota": {
            # 兼容旧字段：个人配额生效值（已含按用户覆盖）
            "searches_per_day": u["searches"]["limit"],
            "messages_per_day": u["messages"]["limit"],
            "source": {"messages": u["messages"]["source"],
                       "searches": u["searches"]["source"]},
            "today": {"messages": u["messages"]["used"],
                      "searches": u["searches"]["used"]},
            "user": u,
            "org": state["org"],
            # D3-4：应用 Key 调用时返回应用层配额（与个人层独立记账）
            "app": state["app"],
        },
        "note": "每日配额硬限流已生效：个人配额（按 user）+ 租户共享池（X-Org-Id 或应用绑定组织）+ "
                "应用配额（应用 Key，按 app）；0 = 不限制，NULL 配置 = 继承平台默认",
    }


def cost_view(user_id: str, since_days: int = 30) -> Dict[str, Any]:
    """按模型聚合 token 用量并按配置单价换算成本（since_days 收敛到 1~365）。"""
    since_days = max(1, min(since_days, 365))
    per_model = repo.token_usage(user_id, since_days=since_days)

    ip = settings.llm_price_input_per_million
    op = settings.llm_price_output_per_million
    has_price = ip > 0 or op > 0

    total_input = total_output = 0
    cost_by_model = []
    for model, bucket in per_model.items():
        it = bucket["input_tokens"]
        ot = bucket["output_tokens"]
        total_input += it
        total_output += ot
        entry = {"model": model, "input_tokens": it, "output_tokens": ot}
        if has_price:
            entry["cost"] = round((it * ip + ot * op) / 1_000_000, 6)
        cost_by_model.append(entry)

    total_cost = None
    if has_price:
        total_cost = round((total_input * ip + total_output * op) / 1_000_000, 6)

    return {
        "user_id": user_id,
        "since_days": since_days,
        "prices": {
            "input_per_million": ip,
            "output_per_million": op,
            "currency": "CNY",
        },
        "totals": {
            "input_tokens": total_input,
            "output_tokens": total_output,
            "cost": total_cost,
        },
        "by_model": cost_by_model,
        "note": "未配置单价时 cost 为 null，仅报客观 token 数",
    }
