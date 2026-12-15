# -*- coding: utf-8 -*-
"""环境终态验证：快照 → 比较 → 断言（state-based evaluation）。

评测不能只看「模型说了什么」，还要看「执行完之后系统状态对不对」：
- 写操作题：应改的表 hash 必须变（expect_changed）；
- 只读题：所有相关表 hash 必须不变（expect_unchanged）。

用法（Python）：
    from scripts.state_assert import snapshot_db, compare
    b = snapshot_db(["documents", "messages"])
    ... 执行待测操作 ...
    a = snapshot_db(["documents", "messages"])
    ok, report = compare(b, a, expect_changed=["documents"], expect_unchanged=["messages"])
"""
from __future__ import annotations

import hashlib
import json
from typing import Any, Dict, Iterable, List, Sequence, Tuple


def _row_hash(rows: Sequence[Dict[str, Any]]) -> str:
    """规范化序列化后取 sha256 前 16 位（排序键，跨 SQLite/Postgres 稳定）。"""
    blob = json.dumps(list(rows), ensure_ascii=False, sort_keys=True, default=str)
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()[:16]


def snapshot(tables: Dict[str, Sequence[Dict[str, Any]]]) -> Dict[str, Dict[str, Any]]:
    """{表名: [行dict]} → {表名: {count, hash}}。行顺序应由上层按主键排序后传入。"""
    return {name: {"count": len(rows), "hash": _row_hash(rows)}
            for name, rows in tables.items()}


def compare(before: Dict[str, Dict[str, Any]], after: Dict[str, Dict[str, Any]],
            expect_changed: Iterable[str] = (),
            expect_unchanged: Iterable[str] = ()) -> Tuple[bool, Dict[str, Any]]:
    """比较前后快照；返回 (是否通过, 报告)。"""
    expect_changed = list(expect_changed or [])
    expect_unchanged = list(expect_unchanged or [])
    names = sorted(set(before) | set(after))
    changed, unchanged, missing = [], [], []
    for n in names:
        if n not in before or n not in after:
            missing.append(n)
            continue
        if before[n].get("hash") != after[n].get("hash"):
            changed.append(n)
        else:
            unchanged.append(n)
    reasons: List[str] = []
    for n in expect_changed:
        if n not in changed:
            reasons.append(f"期望变更但未变: {n}")
    for n in expect_unchanged:
        if n in changed:
            reasons.append(f"期望不变却被改: {n}")
    for n in missing:
        reasons.append(f"快照缺表: {n}")
    return (not reasons), {"changed": changed, "unchanged": unchanged,
                           "missing": missing, "reasons": reasons}


def snapshot_db(table_names: Sequence[str]) -> Dict[str, Dict[str, Any]]:
    """从当前配置的数据库取若干表快照（按主键/id 排序后 hash）。"""
    import sqlalchemy as sa

    from src.db import engine as db
    from src.db.engine import metadata

    out: Dict[str, Any] = {}
    for name in table_names:
        t = metadata.tables.get(name)
        if t is None:
            raise KeyError(f"未知表: {name}")
        order_col = t.c.id if "id" in t.c.keys() else None
        stmt = sa.select(t)
        if order_col is not None:
            stmt = stmt.order_by(order_col.asc())
        rows = db.fetch_all(stmt)
        out[name] = snapshot({name: rows})[name]
    return out


__all__ = ["snapshot", "compare", "snapshot_db", "_row_hash"]
