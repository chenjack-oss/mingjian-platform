# -*- coding: utf-8 -*-
"""服务层公共序列化与脱敏视图（不依赖 FastAPI）。"""
from __future__ import annotations

import datetime as dt
from typing import Any, Dict, List, Optional


def serialize_row(row: Optional[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    """把 datetime 统一转 ISO 字符串；None 原样返回。"""
    if row is None:
        return None
    out: Dict[str, Any] = {}
    for k, v in row.items():
        out[k] = v.isoformat() if isinstance(v, dt.datetime) else v
    return out


def serialize_rows(rows: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    return [serialize_row(r) for r in rows if r is not None]


def public_user(row: Dict[str, Any]) -> Dict[str, Any]:
    """对外用户视图：剔除主/旧 Key 哈希与 `_` 开头的内部上下文键（最小暴露原则）。"""
    out = serialize_row(row) or {}
    out.pop("api_key_hash", None)
    out.pop("prev_key_hash", None)
    for k in [k for k in out if str(k).startswith("_")]:
        out.pop(k, None)
    return out


def app_key_public(row: Dict[str, Any]) -> Dict[str, Any]:
    """应用 Key 对外视图：绝不返回 key_hash / prev_key_hash（明文只现一次）。"""
    out = serialize_row(row) or {}
    out.pop("key_hash", None)
    out.pop("prev_key_hash", None)
    return out
