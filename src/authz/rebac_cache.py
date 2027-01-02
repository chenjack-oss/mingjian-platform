# -*- coding: utf-8 -*-
"""ReBAC 缓存（P4）：把「用户的所有下级集合」缓存，加速高频判定。

## 为什么需要

`is_manager_of` 原来每次「沿 reports_to 链实时查 DB」——在「每次工具调用都要判权限」
的高频场景下是瓶颈。缓存「用户的下级集合」后，判定退化为「一次 set 成员检查」O(1)。

## 设计

- 复用 `redis_client.cache_get/cache_set`（内部处理 JSON 序列化 + Redis 不可用降级）
- 缓存 key：`mj:rebac:down:{user_id}`，TTL 5 分钟（组织变动靠 TTL 兜底）
- **Redis 不可用时 cache_get 返回 None → 自动回退实时 BFS，功能不降级**
- `invalidate(user_id)`：组织变动时主动失效（员工转部门/换上级时调用）
"""
from __future__ import annotations

import json
from typing import Set

# 下级集合缓存 TTL（秒）。组织变动最迟 5 分钟后生效；敏感场景可主动 invalidate。
_REBAC_TTL = 300


def _cache_key(user_id: str) -> str:
    return f"mj:rebac:down:{user_id}"


def downstream_ids(user_id: str, max_depth: int = 6) -> Set[str]:
    """取用户的所有下级（缓存优先；Redis 不可用则实时 BFS，不降级功能）。"""
    if not user_id:
        return set()

    from src.cache import redis_client as _rc

    key = _cache_key(user_id)
    try:
        cached = _rc.cache_get(key)
        if isinstance(cached, list):
            return set(cached)
    except Exception:          # noqa: BLE001 缓存读失败 → 回退实时查
        pass

    ids = _compute_downstream(user_id, max_depth)
    try:
        _rc.cache_set(key, sorted(ids), ttl=_REBAC_TTL)
    except Exception:          # noqa: BLE001 缓存写失败不影响返回
        pass
    return ids


def invalidate(user_id: str) -> None:
    """组织变动时主动失效（员工转部门/换上级）。失败静默。"""
    if not user_id:
        return
    try:
        from src.cache import redis_client as _rc
        _rc.cache_delete(_cache_key(user_id))
    except Exception:          # noqa: BLE001
        pass


def invalidate_chain(user_id: str, max_depth: int = 6) -> None:
    """失效 user_id **及其所有上级**的下级集合缓存（沿 reports_to 向上走）。

    为什么不能只清 `invalidate(user_id)`：`mj:rebac:down:{uid}` 缓存的是「uid 的所有下级」，
    员工换上级 / 离职 / 关系变更时，受影响的是**其祖先管理者**的下级集合——
    只清本人缓存等于没清。深度上限与 `is_manager_of` 的 BFS(6) 对齐，防脏数据成环。
    Redis 不可用时 `cache_delete` 静默失败（功能回退实时 BFS，不降级）。
    """
    if not user_id:
        return
    ids = {str(user_id)}
    try:
        import sqlalchemy as sa

        from src.db import engine as db
        from src.db.engine import user_relations as ur

        frontier = {str(user_id)}
        for _ in range(max_depth):
            if not frontier:
                break
            rows = db.fetch_all(
                sa.select(ur.c.object_id)
                .where(ur.c.subject_id.in_(list(frontier)))
                .where(ur.c.relation == "reports_to")
            )
            nxt = {str(r["object_id"]) for r in rows if r.get("object_id")} - ids
            if not nxt:
                break
            ids |= nxt
            frontier = nxt
    except Exception:          # noqa: BLE001 —— 查关系失败也至少清本人缓存
        pass
    for uid in ids:
        invalidate(uid)


def _compute_downstream(user_id: str, max_depth: int = 6) -> Set[str]:
    """BFS：从 user_id 出发，找所有「沿 reports_to 向下」能到达的下级。

    reports_to 方向：subject（下级）→ object（上级）。
    所以「user 的下级」= 「所有 reports_to = 本节点」的 subject，再对其递归。
    max_depth 必须有上限：脏数据成环时防死循环。
    """
    import sqlalchemy as sa

    from src.db import engine as db
    from src.db.engine import user_relations as ur

    seen: Set[str] = set()
    frontier: Set[str] = {user_id}
    for _ in range(max_depth):
        if not frontier:
            break
        rows = db.fetch_all(
            sa.select(ur.c.subject_id)
            .where(ur.c.object_id.in_(list(frontier)))
            .where(ur.c.relation == "reports_to")
        )
        nxt: Set[str] = set()
        for r in rows:
            sid = r["subject_id"]
            if sid not in seen and sid != user_id:
                seen.add(sid)
                nxt.add(sid)
        frontier = nxt
    return seen
