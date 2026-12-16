# -*- coding: utf-8 -*-
"""字段校验（预算 / 应用配额 / Key 有效期）：API 与服务层共用，抛 ValueError 供调用方按层翻译。

为什么抛 ValueError 而不是 ServiceError：组织/部门路由历史上已按 `except ValueError → 400`
处理；服务层内部再把它翻译成 BadRequestError，两条路径的错误文案保持一致。
"""
from __future__ import annotations

from typing import Any, Optional

from src.governance import budget as budget_mod

BUDGET_ACTIONS = budget_mod.ACTIONS


def budget_cny(val: Any) -> Optional[float]:
    """预算金额（元）：None=清除；否则 (0, 1e9]。"""
    if val is None:
        return None
    try:
        f = float(val)
    except (TypeError, ValueError):
        raise ValueError("budget_cny 必须是数字（清除预算传 null）")
    if not (0 < f <= 1_000_000_000):
        raise ValueError("budget_cny 必须大于 0 且不超过 1e9（清除预算传 null）")
    return round(f, 6)


def budget_tokens(val: Any) -> Optional[int]:
    """预算 token 数：None=清除；否则 (0, 1e13]。"""
    if val is None:
        return None
    try:
        iv = int(val)
    except (TypeError, ValueError):
        raise ValueError("budget_tokens 必须是整数（清除预算传 null）")
    if iv <= 0 or iv > 10 ** 13:
        raise ValueError("budget_tokens 必须大于 0 且不超过 1e13（清除预算传 null）")
    return iv


def budget_action(val: Any) -> str:
    """超预算动作：alert / downgrade / block。"""
    s = "" if val is None else str(val).strip()
    if s not in BUDGET_ACTIONS:
        raise ValueError("budget_action 必须是 alert / downgrade / block 之一")
    return s


def app_quota_field(field: str, val: Any) -> Optional[int]:
    """应用级每日配额：None=继承平台默认；0=不限；上限 1e7。"""
    if val is None:
        return None
    try:
        iv = int(val)
    except (TypeError, ValueError):
        raise ValueError(f"{field} 必须是整数（0=不限制，null=继承平台默认）")
    if iv < 0 or iv > 10_000_000:
        raise ValueError(f"{field} 必须在 0~10000000 之间（0=不限制）")
    return iv


def app_ttl_field(field: str, val: Optional[int]) -> Optional[int]:
    """应用 Key 有效期（天）：None=用默认；0~3650。"""
    if val is None:
        return None
    try:
        iv = int(val)
    except (TypeError, ValueError):
        raise ValueError(f"{field} 必须是整数")
    if iv < 0 or iv > 3650:
        raise ValueError(f"{field} 必须在 0~3650 之间")
    return iv
